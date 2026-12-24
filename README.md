# plex-stack-mcp

A custom MCP server to drive your whole Plex stack from Claude:
**Sonarr** (×2: standard + anime), **Radarr** (×2: standard + remux), **Prowlarr**, **qBittorrent**,
**Plex** (including custom posters and backgrounds), **Seerr** and **Wizarr**, all through a reverse proxy.

Also covers **Tautulli** (watch statistics), **Scrutiny** (disk health) and the stack's **Docker containers** (status, logs, restart).

105 tools, read and write. Destructive actions require explicit confirmation.

## Installation (Windows)

1. Install [uv](https://docs.astral.sh/uv/) in PowerShell:
   ```powershell
   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
   ```
2. Unzip the project, for example into `C:\mcp\plex-stack-mcp`.
3. Copy `config.example.yaml` to `config.yaml` and fill in the URLs and keys.
4. Test the configuration and access to each service through the proxy:
   ```powershell
   cd C:\mcp\plex-stack-mcp
   uv run plex-stack-mcp --config config.yaml --check
   ```
   Each instance must answer `"ok":true` with its version.

## Connecting the server to Claude

**Claude Desktop**: open `%APPDATA%\Claude\claude_desktop_config.json` and add:

```json
{
  "mcpServers": {
    "plex-stack": {
      "command": "uv",
      "args": ["run", "--directory", "C:\\mcp\\plex-stack-mcp", "plex-stack-mcp",
               "--config", "C:\\mcp\\plex-stack-mcp\\config.yaml"]
    }
  }
}
```

You can also keep secrets out of the file with an `"env": { "SONARR_API_KEY": "..." }` block,
which feeds the `${...}` placeholders in `config.yaml`. Then restart Claude Desktop.

**Claude Code**:
```powershell
claude mcp add plex-stack -- uv run --directory C:\mcp\plex-stack-mcp plex-stack-mcp --config C:\mcp\plex-stack-mcp\config.yaml
```

## Docker container on the Plex server (HTTP mode)

The MCP then runs as `streamable-http` on port 8765, protected by an **MCP access key** (not to be confused
with the service keys).

The image is published by GitHub Actions to `ghcr.io/lasardinetechnologique/arr_mcp`, for amd64 and arm64:
`latest` (and `1`) after tests pass, `staging` for the latest build of `main`, and one tag per commit.
It is rebuilt every Sunday to pick up Python base image updates.

1. On the server, all you need is `docker-compose.yml` and `.env.example`:
   ```bash
   cp .env.example .env
   docker compose pull
   docker compose run --rm plex-stack-mcp plex-stack-mcp --generate-token   # -> MCP_AUTH_TOKEN in .env
   ```
   Fill in the rest of `.env`: the instances (see below), their URLs and keys.
2. Run `docker compose up -d`, then `docker compose ps` should show `healthy`.
3. Check the services from inside the container:
   `docker compose exec plex-stack-mcp plex-stack-mcp --check`
4. Publish `http://127.0.0.1:8765` through your reverse proxy under a dedicated hostname (e.g. `https://mcp.example.com`, declared in
   `MCP_ALLOWED_HOSTS`). The MCP endpoint is `/mcp`; `/healthz` is public.

### Instances: as many as you want, named as you want

`PLEX_STACK_INSTANCES` lists the instances, comma-separated. The names are yours, and they are what
Claude uses (the `instance` parameter, and in your requests: "add Frieren to sonarr_anime"):

```dotenv
PLEX_STACK_INSTANCES=sonarr,sonarr_anime,radarr,radarr_4k,films:radarr,prowlarr,qbittorrent,plex,seerr,wizarr
```

- **Type**: inferred from the start of the name (`sonarr_anime` → sonarr, `radarr-4k` → radarr).
  Otherwise write `name:type` (`films:radarr`) or set `<NAME>_TYPE`.
- **Variables**: each instance reads variables prefixed with its name in upper case, `-` becoming `_`
  (`radarr-4k` → `RADARR_4K_URL`, `RADARR_4K_API_KEY`). The full list is in `.env.example`:
  `_URL`, `_API_KEY` (*arr, Seerr, Wizarr), `_TOKEN` (Plex, optional: see [Linking Plex](#linking-plex)), `_USERNAME`/`_PASSWORD` (qBittorrent),
  `_TYPE`, `_READ_ONLY`, `_VERIFY_SSL`, `_TIMEOUT`, `_BASIC_AUTH_USER`/`_BASIC_AUTH_PASSWORD` or `_BASIC_AUTH=false`.
- **Secrets in files**: any variable also accepts a `_FILE` suffix (`SONARR_API_KEY_FILE=/run/secrets/sonarr`).
- Several instances of the same type are fine: tools then require `instance`, and `stack_instances` lists them.
- **YAML instead**: mount a config file (same format as `config.example.yaml`) and set
  `PLEX_STACK_CONFIG=/app/config.yaml` without `PLEX_STACK_INSTANCES`.

Run `docker compose exec plex-stack-mcp plex-stack-mcp --check` after any change: it lists every instance with its status.

**Plex**: from the container, Plex is reached through the Docker host (`http://host.docker.internal:32400`), not through
its public URL. If Plex is set to "Secure connections: Required", use the URL
`https://<ip-with-dashes>.<hash>.plex.direct:32400` (shown in Plex Web > Settings > Remote Access).

**Internal URLs**: to avoid the round trip through the reverse proxy, put the internal Docker URLs in `.env`
(`SONARR_URL=http://sonarr:8989`…), leave `PROXY_USER` empty and attach the container to the stack's
Docker network (commented-out `networks` block in `docker-compose.yml`).

**Posters from a file**: drop the images in `./artwork` on the server; for `plex_upload_artwork_file`,
the path is `/artwork/my-image.jpg`.

**Connecting Claude to the container**:
- Claude Code: `claude mcp add --transport http plex-stack https://mcp.example.com/mcp --header "Authorization: Bearer <key>"`
- claude.ai / Claude Desktop (Settings > Connectors > Add custom connector): these clients don't send
  a fixed header; use the URL `https://mcp.example.com/mcp?key=<key>`. The key then shows up in the reverse proxy's
  HTTP logs: disable query string logging for this frontend, or rotate the key if it leaks.

Several keys are accepted (`MCP_AUTH_TOKEN=key1,key2`), so you can rotate them without downtime. Without a key, the server refuses
to start in HTTP mode (except with `--no-auth`, reserved for a proxy that authenticates by itself).

**House rules**: `MCP_EXTRA_INSTRUCTIONS` adds your own rules, sent to every client with each connection: what to do, what not
to do, and which means to prefer (`Adding a movie: 1. Seerr request 2. Radarr directly`: the next one is only used if the
previous one fails). See the example in `.env.example`. It is a guide for the model, not a lock.

## Reverse proxy: things to watch

- **Authelia, Authentik and other forward-auth setups**: API calls can't get through a login page.
  Add a bypass rule for the API paths, which stay protected by their own key:
  `/api/*` for the *arr apps, Seerr and Wizarr, `/api/v2/*` for qBittorrent. For Plex, use a subdomain without forward-auth.
- **Proxy basic auth** or **Cloudflare Access**: use `basic_auth` or `headers` in `defaults`
  (see `config.example.yaml`).
- **qBittorrent**: the server sends the expected `Referer` and `Origin` headers. If you still get a 401 or 403,
  disable "Enable Cross-Site Request Forgery (CSRF) protection" or "Enable Host header validation"
  in Options > Web UI, or add your domain to the list of allowed domains.
- **Self-signed certificate**: `verify_ssl: false`, or the path to your CA certificate.

## Linking Plex

Leave the Plex token out of the configuration and ask Claude to "link Plex". The `plex_login` tool returns a
plex.tv URL: open it, sign in with the account that **owns** the server, then tell Claude it is done.

The token is written to `MCP_DATA_DIR` (`/data` in the image, `./data` elsewhere) with owner-only permissions, and is never
shown in the conversation. Mount a volume there, otherwise you will have to link Plex again whenever the container is recreated.
To revoke it, remove `plex-stack-mcp` from your account's authorized devices on plex.tv.

You can still set a token yourself (`PLEX_TOKEN`, or `token:` in YAML): it then takes precedence and `plex_login` is disabled.
In Plex Web, open a movie, then `⋯` > *Get Info* > *View XML*: the URL ends with `X-Plex-Token=XXXX`.

## What you can ask Claude

- "Add Frieren to sonarr_anime and start the search"
- "What's stuck in the radarr_remux queue? Remove the failed releases and blocklist them"
- "Which Seerr requests are pending? Approve the ones from Alex"
- "Review the posters of my movies: only the title may appear on them, in French or in the original language"
- "Put this poster on season 2 of The Bear: https://…"
- "Apply C:\Posters\dune.png as the poster for the movie Dune in Plex"
- "List torrents that have been stopped for more than a week with a ratio above 2"
- "Create a Wizarr invitation valid for 7 days that grants 30 days of access"
- "Which Prowlarr indexers are failing?"

## Tools

| Area | Tools |
|---|---|
| General | `stack_instances`, `stack_health`, `stack_query` (read-only SQL over API lists and media files), `stack_raw_api` (any API route) |
| Sonarr and Radarr (shared) | `arr_config`, `arr_queue`, `arr_queue_remove`, `arr_calendar`, `arr_history`, `arr_wanted`, `arr_command`, `arr_release_search`, `arr_release_grab`, `arr_import_check`, `arr_import_files` |
| Files | `media_files`, `media_analyze`, `media_screenshots` |
| Sonarr | `sonarr_lookup`, `sonarr_list_series`, `sonarr_get_series`, `sonarr_add_series`, `sonarr_update_series`, `sonarr_delete_series`, `sonarr_episodes`, `sonarr_set_episodes_monitored`, `sonarr_search`, `sonarr_delete_episode_files` |
| Radarr | `radarr_lookup`, `radarr_list_movies`, `radarr_get_movie`, `radarr_add_movie`, `radarr_update_movie`, `radarr_delete_movie`, `radarr_search`, `radarr_delete_movie_file` |
| Prowlarr | `prowlarr_indexers`, `prowlarr_test_indexers`, `prowlarr_set_indexer_enabled`, `prowlarr_search`, `prowlarr_grab`, `prowlarr_applications`, `prowlarr_sync_apps` |
| qBittorrent | `qbit_list`, `qbit_torrent_details`, `qbit_add`, `qbit_action`, `qbit_delete`, `qbit_categories`, `qbit_set_category`, `qbit_tags`, `qbit_transfer`, `qbit_set_limits` |
| Plex | `plex_login`, `plex_libraries`, `plex_scan_library`, `plex_search`, `plex_list_library`, `plex_get_item`, `plex_list_artwork`, `plex_view_posters`, `plex_review_posters`, `plex_check_poster`, `plex_find_poster`, `plex_set_artwork_from_url`, `plex_upload_artwork_file`, `plex_select_artwork`, `plex_save_poster`, `plex_lock_artwork`, `plex_refresh_item`, `plex_mark_watched`, `plex_sessions`, `plex_recently_added`, `plex_empty_trash`, `plex_delete_item` |
| Seerr | `seerr_search`, `seerr_requests`, `seerr_request_action`, `seerr_create_request`, `seerr_delete_request`, `seerr_media`, `seerr_delete_media`, `seerr_users`, `seerr_issues`, `seerr_issue_update` |
| Wizarr | `wizarr_users`, `wizarr_set_user_enabled`, `wizarr_extend_user`, `wizarr_set_user_expiry`, `wizarr_reset_password`, `wizarr_delete_user`, `wizarr_invitations`, `wizarr_create_invitation`, `wizarr_delete_invitation`, `wizarr_libraries_and_servers`, `wizarr_activity`, `wizarr_status` |
| Tautulli | `tautulli_stats`, `tautulli_history`, `tautulli_users`, `tautulli_library_usage` |
| Scrutiny | `scrutiny_disks`, `scrutiny_disk_details` |
| Docker | `docker_containers`, `docker_logs`, `docker_restart` |

### Safety

- **Destructive actions**: `*_delete_*`, `arr_queue_remove`, `arr_import_files`, `plex_set_artwork_from_url`, `plex_upload_artwork_file`, `plex_select_artwork`, `qbit_delete`, `plex_empty_trash`, and `stack_raw_api` with DELETE.
  Without `confirm=true`, they do nothing and return a preview of what would be deleted.
- **`read_only: true`** on an instance blocks all writes to that instance.
- **Docker**: never give this server the Docker socket itself. Run HAProxy with
  [`docker-proxy.cfg`](docker-proxy.cfg) on an internal network (it only allows listing, logs and restart), point `DOCKER_URL` at it, and set `DOCKER_PROJECT` to
  your Compose project name: the tools only see that project. Logs may contain sensitive data, and they are sent to Claude.
- Your keys stay on your machine. The server only contacts the URLs in `config.yaml`.

### Plex posters: how it works

`plex_set_artwork_from_url` asks Plex to download the image, so the Plex server must be able to reach the URL.
`plex_upload_artwork_file` uploads a file that exists on the PC running the MCP. In both cases the field
is then **locked** (`lock=true` by default), so Plex doesn't put its own poster back on a refresh.
This works for movies, shows, seasons, episodes (thumbnail) and collections. `kind="art"` targets the background.

**Title-only posters**: `plex_check_poster` only checks the current poster. `plex_find_poster` looks for a poster showing nothing but the title, on TMDB and then among the ones Plex offers. A poster chosen by hand needs a confirmation, which shows the extra text found on it. A vision model on OpenRouter
transcribes each candidate, and the server compares the text with the known titles. A sure match is applied and locked; otherwise
the closest ones are shown so that you can decide. Posters are sent to OpenRouter, nothing else. Settings:

| Variable | Meaning |
|---|---|
| `TMDB_API_KEY` | recommended, free (themoviedb.org > Settings > API) |
| `OPENROUTER_API_KEY` | required |
| `POSTER_LANGUAGES` | accepted title languages besides the original one, in order (default `en`) |
| `POSTER_MODEL` | vision model (default `mistralai/mistral-5-nano`) |
| `POSTER_MIN_CONFIDENCE` | below this, you are asked (default `0.9`) |
| `POSTER_FOLDERS` | optional: movie library folders where the chosen poster is also written |

With `POSTER_FOLDERS`, every poster chosen through the tools is also written as `poster.jpg` in the folder of the movie, replacing
the existing one. No other file is touched. Mount the libraries **at the same paths as in the Plex container**, and run the
container as the owner of the files:

```yaml
    user: "1000:1000"
    environment:
      POSTER_FOLDERS: /data/movies
    volumes:
      - /srv/movies:/data/movies   # same as in the plex service
```

### Checking downloads before the import

`arr_import_check` lists the downloads that Sonarr/Radarr did not import, with the reason. If `MEDIA_FOLDERS` is set, it also reads
the real content of each file with MediaInfo (resolution, codec, HDR, duration, audio and subtitle languages) and reports what
contradicts the name: fake 4K, missing French audio, sample, truncated file. `media_screenshots` shows frames of a file, to check that it is the right title (needs ffmpeg,
included in the Docker image). `arr_import_files` then asks Sonarr/Radarr to import
them, by copy or hard link so that seeding goes on. This server itself never writes to these folders, so mount them read-only,
**at the same paths as in the Sonarr and Radarr containers**:

```yaml
    environment:
      MEDIA_FOLDERS: /downloads,/media
    volumes:
      - /srv/downloads:/downloads:ro
      - /srv/media:/media:ro
```

### Questions about a whole library

`stack_query` lets the model answer questions such as "how many movies have no poster file?" with one SQL query. It loads API lists
(GET only) and file listings into a temporary in-memory SQLite database, where only `SELECT` is possible: no code is executed, nothing
can be changed, and credentials are masked beforehand. File listings need `MEDIA_FOLDERS` to include the library folders, mounted
at the same paths as in Sonarr/Radarr (read-only is enough).

### Changing many items at once

Every `stack_query` result is also a frozen selection. `bulk_run` applies one tool to all its rows after a single preview and
confirmation, in the background; `bulk_job` gives the progress, cancels, and returns the failed items as a new selection.
Possible tools: posters from files or URLs (always locked, and the lock is checked in Plex), `plex_save_poster`,
`plex_lock_artwork`, `plex_refresh_item` and `radarr_search`. Nothing that deletes can be run in bulk. Jobs are kept in memory:
a restart of the server stops them.

### What has no dedicated tool (reachable via `stack_raw_api`)

The tools cover everyday use. Administration goes through `stack_raw_api` (any API route):
- *arr: health (`GET /health`), manual import of stuck downloads (`/manualimport`), blocklist, renaming,
  quality profiles, custom formats, download clients, import lists, notifications, backups, logs;
- Prowlarr: adding or editing indexers; qBittorrent: preferences, RSS, file priority;
- Plex: fixing matches, editing metadata, collections and playlists, stopping a stream;
  sharing the server with friends goes through plex.tv, which is not configured;
- Seerr: user permissions and quotas, settings.

### Check against your version

- **Wizarr**: routes verified against the Wizarr v2026.12.1 Swagger spec; reads tested live.
- **Tautulli**, **Scrutiny**: written from their source code, not tested live yet.
- **Seerr**: reads tested live on Seerr 3.5.2.

## Development

```bash
uv venv && uv pip install -e ".[dev]"
uv run pytest        # offline tests (mocked services)
```

## License

[MIT](LICENSE)
