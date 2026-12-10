# dragonwilds-status

Who's online on a **RuneScape: Dragonwilds** dedicated server, as a small JSON API
for a dashboard card or a web page: players online now, play time per player
(today / this week / total), recent sessions, peak player count, last world save,
whether the server is paused, game version and Steam build, and the container's
up/down state, CPU and memory.

Single Python file, standard library only.

## How it works

- The Dragonwilds server has no query API, so this follows its log file
  `RSDragonwilds.log` (mounted read-only), like `tail -F`.
- Joins are logged with the *character* name and leaves with the *account* name, so the
  two are matched on the account id both lines carry. A clean "exit to menu" is
  recorded as `left`, anything else as `dropped`.
- On start it replays the rotated `RSDragonwilds-backup-*.log` files and the current log,
  so restarting this service doesn't lose who's online or past sessions. A new log file
  means the game server restarted, so everyone online is recorded as bumped
  (`server restart`).
- Finished sessions are kept in `data/history.json` (deduplicated, so replaying a log
  never double-counts; last 3000 kept).
- Container state, CPU and memory come from the Docker API through a read-only
  [docker-socket-proxy](https://github.com/Tecnativa/docker-socket-proxy) that only
  allows `GET /containers/<GAME_CONTAINER>/json` and `.../stats?stream=false`. The
  Steam build id and update time come from the server's `steamapps/appmanifest_*.acf`.
  Both are optional.
- **Raw log lines are never exposed**: they contain the join password and player IPs.
  Only parsed fields (names, times, counts) appear in the output.

## API

- `GET /healthz` → `ok`
- `GET /status` → JSON:

```json
{
  "generated": 1760000000.0,
  "server": {"state": "up", "status": "running", "started": 1759990000.0, "restarts": 0,
             "docker_error": null, "log_started": 1759990010.0, "world": "Example World",
             "version": 251384, "paused": false, "last_save": 1759999900.0, "saves": 12,
             "cpu_pct": 4.2, "mem": 2147483648, "mem_limit": 8589934592,
             "build": "1234567", "build_updated": 1759000000},
  "capacity": 6,
  "online_now": 1,
  "online": [{"name": "Alice", "since": 1759999000.0}],
  "players": [{"name": "Alice", "total_s": 36000, "week_s": 7200, "today_s": 1800,
               "sessions": 14, "last_seen": 1760000000.0, "online": true, "since": 1759999000.0}],
  "today": {"play_s": 1800, "players": 1},
  "peak": {"n": 3, "at": 1759500000.0},
  "recent": [{"name": "Bob", "start": 1759900000.0, "end": 1759903600.0, "how": "left"}]
}
```

`server.state` is `up`, `down` or `unknown` (no Docker data). Times are Unix seconds.

## Quick start (Docker Compose)

1. `cp .env.example .env` and set `DW_LOG_DIR` to the server's
   `RSDragonwilds/Saved/Logs` folder, `GAME_CONTAINER` to the server's container name
   and `TZ` to your time zone. Optionally set `DW_STEAMAPPS_DIR`.
2. `mkdir -p data && sudo chown 1000:1000 data`
3. `docker compose up -d --build`
4. `curl -s http://127.0.0.1:8087/status | python3 -m json.tool`

The Docker proxy is the Compose profile `docker`, switched on by
`COMPOSE_PROFILES=docker` in `.env`. If the game server is not in Docker, set
`COMPOSE_PROFILES=` (empty) instead: the proxy is not started, the status service gets
an empty `DOCKER_API`, `server.state` is `unknown` and players still come from the log.
Nothing in `compose.yaml` needs editing. Use `.env` (or the shell environment) for
this switch rather than `--profile docker`, because the same variable also sets
`DOCKER_API`.

Needs Docker Compose v2.20 or later (for the optional `depends_on`).

## Configuration

Compose reads `.env`; the container gets the variables listed under `environment:`.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `DW_LOG_DIR` | yes | – | Host folder containing `RSDragonwilds.log` (mounted read-only at `/logs`) |
| `DW_STEAMAPPS_DIR` | no | `./steamapps` | Host `steamapps` folder of the server install (build id) |
| `GAME_CONTAINER` | no | `rsdw` | Container name of the game server |
| `DW_STATUS_BIND` | no | `127.0.0.1` | Host address `/status` is published on |
| `DW_STATUS_PORT` | no | `8087` | Host port |
| `TZ` | no | `UTC` | Time zone that decides what "today" means |
| `DEFAULT_MAX_PLAYERS` | no | `6` | Shown until the log reports the build's player limit |
| `CORS_ORIGIN` | no | – | Adds `Access-Control-Allow-Origin`. Set it only if a web page on another origin reads `/status` from the browser; a server-side proxy is preferable |
| `COMPOSE_PROFILES` | no | `docker` (in `.env.example`) | `docker` runs the Docker proxy and turns on container state, CPU and memory; empty runs without Docker data |

Inside the container (normally left alone): `LOG_DIR` (`/logs`), `STEAM_DIR` (`/steam`),
`DATA_DIR` (`/data`), `LISTEN_HOST` (`0.0.0.0`), `PORT` (`8087`), `KEEP_SESSIONS` (`3000`).
`DOCKER_API` (Docker API base URL, empty disables Docker data) is set by `compose.yaml`
from `COMPOSE_PROFILES`, not from `.env`; when running `dwstatus.py` without Compose it
defaults to `http://dockerproxy:2375`.

## Security notes

- The output contains player names and play times. Publish it only where that is OK;
  by default it is bound to loopback.
- The game's log folder is mounted read-only, and the service never returns raw log
  lines (they contain the join password and player IPs).
- The Docker socket is only reachable through the proxy, and the proxy's network is
  internal. Its rules (`dockerproxy/haproxy.cfg.template`) replace the image's
  `CONTAINERS=1` set and allow exactly two calls, both GET and both for the one
  container named in `GAME_CONTAINER`: inspect (`/containers/<name>/json`) and a
  one-shot stats read (`/containers/<name>/stats?stream=false`). Listing containers,
  other containers, archive/export/logs/attach and every non-GET method get 403, so
  the proxy can't be used to read other containers' environment variables.
  `GAME_CONTAINER` is inserted into the rule as a regular expression: use a plain
  container name.
- The container runs as uid 1000 with a read-only root filesystem, no capabilities and
  `no-new-privileges`. Only `data/` is writable.

## Tests

```sh
python3 -m unittest discover -s tests
```

`tests/session.log` is a log excerpt in the real server format with synthetic player
names, ids and addresses.

## Related

The companion **game-agent** project uses the same log parser to add password-gated
wake/restart/save download for several game servers.

## License

MIT, see [LICENSE](LICENSE).
