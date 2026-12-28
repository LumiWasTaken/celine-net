# Running celine-net as a service (Docker)

The stack is one compose project, meant for a service VM or any machine with Docker.
It needs no GPU: the models run on other machines and you add them in the app. The
reranker is optional in the stack (profile `reranker`, on the CPU or on this machine's
GPU). Every other service except `celine` is optional too: see Profiles.

```
 browser ──► [reverse proxy, https] ──► celine :8766 (the only published port)
                                          ├─► discord-link :8768   the Discord account
                                          ├─► wa-link      :8767   the WhatsApp linked device
                                          ├─► searxng      :8080   web search
                                          ├─► reranker     :8080   orders archive search results
                                          ├─► shellbox     :8770   your agent's own Linux computer
                                          ├─► browser      :8771   your agent's own Brave
                                          └─► model servers        added in Settings, Models
 ./data/:  app/   keys-public/   discord-link/   wa-link/   reranker/   shellbox/
```

| Service | Image | What it does |
|---|---|---|
| `celine` | `celine-app` | The server and the web UI. |
| `discord-link` | `celine-discord-link` | Owns the Discord login, keeps a journal, serves your agent's Discord read tools. |
| `wa-link` | `celine-wa-link` | Owns the WhatsApp linked device, keeps a journal, serves your agent's WhatsApp read tools. |
| `searxng` | `searxng/searxng` | A private metasearch engine for your agent's web skill. |
| `reranker` | `ggml-org/llama.cpp:server` | bge-reranker-v2-m3 on llama-server, for the Reranking role. Only with the profile `reranker`. |
| `shellbox` | `celine-shellbox` | Your agent's own Debian computer, where its terminals run. |
| `browser` | `celine-browser` | Your agent's own Brave on a screen of its own, with the same home as the shellbox. |

## Profiles

`COMPOSE_PROFILES` in `.env` picks the optional services: `shellbox` (its computer),
`shellbox-reset` (its morning reset), `browser`, `discord`, `whatsapp`, `web` (SearXNG)
and `reranker`. `.env.example` lists them. The app starts with none of them; a service you do
not start needs none of its keys, and its feature can be switched off in Settings,
Features (docs/customize.md). `SHELLBOX_RESET_AT` (HH:MM in `TZ`, default `04:00`) is
the hour of the shellbox's daily reset, run by the `shellbox-manager` service of the
`shellbox-reset` profile.

Every long-running service restarts on its own (`unless-stopped`) and has a health
check; `docker compose ps` shows the result. Only `celine` publishes a port; the others
are reached by service name on the project's network.

## First start

Needs Docker Engine 20.10 or newer with Compose v2.

```sh
cd celine-net
cp .env.example .env      # the images from the registry, the profiles, the time zone
docker compose pull && docker compose up -d --no-build
docker compose ps         # every service turns "healthy" within a minute
```

With an empty `.env`, `docker compose up -d` pulls the prebuilt images and starts the
app (`.env.example` lists what `.env` may set: `CELINE_DATA_DIR`, the profiles, the
published port, the images, the time zone). To build locally, run `docker compose -f
docker-compose.yml -f docker-compose.build.yml up -d --build`. The images are built for
x86-64. A model server on the same machine is reached at
`http://host.docker.internal:<its port>` and listens on 0.0.0.0. The stack makes its own
keys: the app, at its start and before it reports healthy, writes `./data/app/keys/` once
(`shell.key`, `browser.key`, `connector.key`, `shellbox-llm.key` and `searxng.key`, mode
600) and writes per-service derived verifiers in `./data/keys-public/` (`0755`
subdirectories): `shellbox/shell.hash` and `shellbox/shellbox-llm.key`,
`browser/browser.hash`, `connectors/connector-clients` (`live:<key>:owner`), and
`searxng/settings.yml` plus `searxng/limiter.toml`. Existing keys are kept; if you
delete one, the next start creates a new key and updates its derived file. Leaving a
profile out starts fewer services, while the app still prepares every key.

Add your passkey (see Login): open http://localhost:8766 (not 127.0.0.1, which passkeys
do not accept), enter the setup code (`docker compose exec -u celine celine cat /data/app/setup-code.txt`) and add the
passkey. A new install has no models, no accounts and an empty archive. After you log in, Setup
walks you through it: naming the agent, telling it about you, connecting a model and turning
features on. Everything can be changed later in Settings:

1. **Settings, General.** Your name (what your agent calls you; `{{username}}` in its
   instructions) and your time zone (set `TZ` in `.env` to the same zone).
2. **Settings, Models.** Add the server your models run on (llama-swap, Ollama,
   llama-server, or a cloud provider with its key), then pick models for the roles you
   use (Chat, Tasks, Writing, Titles and descriptions, Decision model, Embeddings,
   Reranking, Photo descriptions, Browser screenshots, Image generation, Music generation,
   Dictation, Read aloud). A role
   may list models on several servers: the first that answers does the work. Until a
   chat model is set, a message you send waits, and the chat says why.
3. **Settings, Discord.** "Log in with QR code", then scan the code in the Discord app
   on your phone (Settings, Scan QR Code). Pick the DMs and servers to keep.
   Logging in with a user account may break Discord's terms; use it at your own risk.
   The connector also reads the profile of each person in the kept chats (bio, pronouns),
   one request every two minutes on the first round and one every fifteen after it.
4. **Settings, WhatsApp.** Scan the code shown there on your phone (WhatsApp,
   Settings, Linked devices, Link a device). The phone then sends its history.
   It is an unofficial client, which WhatsApp does not allow and may ban the number
   for; use it at your own risk.

When a connector loses its internet access, its page in Settings says so. Once it is
back, press Sync now to catch up.

### Images from a registry

To pull prebuilt images: set `CELINE_IMAGES=ghcr.io/lumiwastaken/celine-net` (a fork:
its own `ghcr.io/<owner>/<repo>`) and `CELINE_TAG` in `.env`, then `docker compose pull
&& docker compose up -d --no-build` (`.env.example` sets both). The machine needs only
`docker-compose.yml` and `.env`: the app writes `keys-public/searxng/settings.yml` and
`keys-public/searxng/limiter.toml` from its own image, and Docker makes `./data/` and
`./user-plugins/`, where your plugins go.

## Where the data lives

All state lives on host folders under `${CELINE_DATA_DIR:-./data}/` (`./data/` by
default). Each service mounts only its own folder and its own read-only verifier folder.

| Folder | Mounted in | Holds |
|---|---|---|
| `app/` | `celine` at `/data/app` | `celine.db` (conversations, events, step token counts and timings, settings state), optional `wire.db` (full model requests and raw responses while Interaction log is on), `kb/` (the archive: one database per source, Documents), `notebook/` (your agent's notebook and its index), `documents/` and `blobs/` (files), `settings/` (what Settings saves), `secrets/` (keys typed into Settings, mode 600), `keys/` (the stack's private `*.key` files, mode 600), `prompts/` (your edits on Settings, Advanced, Prompts), `backups/` (see Backups), `terminals/` (everything its terminals printed), `logs/` |
| `keys-public/` | `celine` at `/data/keys-public`; subdirs `:ro` at `/etc/celine-keys/<service>` | Per-service derived verifiers (`0755` subdirs): `shellbox/` (`shell.hash`, `shellbox-llm.key`), `browser/` (`browser.hash`), `connectors/` (`connector-clients`), `searxng/` (`settings.yml`, `limiter.toml`) |
| `discord-link/` | `discord-link` at `/data` | `token` (the Discord login, mode 600), `state.db` (the journal, the chosen DMs and servers), `media/`, `lock` |
| `wa-link/` | `wa-link` at `/data` | `store.db` (the linked device), `state/` (the journal, media, lock) |
| `shellbox/` | `shellbox` and `browser` at `/home/celine` | Your agent's home in its shellbox and browser: its files, scripts, browser profile and downloads. A backup can leave it out. |
| `reranker/` | `reranker` at `/models` | Only with the profile `reranker`: the model, downloaded on first start (about 0.6 GB). Nothing private; a backup can leave it out. |

Your plugins are a folder of their own: `user-plugins/` beside `docker-compose.yml`, which the
app mounts read-only at `/plugins`. Their data goes to `./data/app/plugins/<id>/`.
[plugins.md](plugins.md) shows how to write one.

Nothing secret is in an image or in the compose file. Variables in `.env` reach the
containers as environment variables; everything typed into the app stays in `./data/app/`.
The passkeys, sessions and recovery codes are in `app/auth.db` (mode 600). The app's
folder (`app/`, or `var/` locally) is mode 700 and what the app writes there is its
user's alone (umask 077); `keys-public/` and its four service subdirectories are mode
755, with explicit modes on each file (`0644` hashes and SearXNG files, `0600`
`connector-clients` and `shellbox-llm.key`).

Hand-written configuration (`config/*.toml`, its shipped base in `config/agent/` and the
schedules copied once into `app/settings/`) is part of the app image. Settings changed
in the app go to `app/settings/` and `app/secrets/`, edited prompts to `app/prompts/`.

## Backups

The app can keep nightly backups at the start of each day's first Routine run
(`server/celine/schedules/backups.py`) when Settings, Advanced, Backups kept is above 0
(default 0, off): its notebook (notes, `.versions` and `.trash`, leaving out the
rebuildable `.index.db` files) as `backups/notebook/<date>.tar.xz` and the database as
`backups/db/<date>.db.xz` in `./data/app/`.

For a full copy, stop the stack (the databases are SQLite in WAL mode), archive `./data`
with numeric ownership preserved, and start again:

```sh
docker compose stop
sudo tar czf celine-data-$(date +%F).tgz --numeric-owner -C ./data .
docker compose start
```

Restore into an empty `./data` folder the same way, with the stack stopped:

```sh
docker compose down
sudo rm -rf ./data && mkdir -p ./data
sudo tar xzf celine-data-<date>.tgz --numeric-owner -C ./data
docker compose up -d
```

The archive holds your whole chat history, the Discord login and the WhatsApp device.
Keep it as private as the machine itself. Ensure no other copy of `wa-link/` runs
elsewhere when restoring: WhatsApp allows one process per linked device.

## Updating

Back up first: a new version may migrate the databases, and an older version refuses
a database a newer one has migrated.

```sh
./setup.sh update                                 # guided updater (or setup.bat update)
git pull && docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
docker compose pull && docker compose up -d       # from the registry
```

`./data/` is kept across updates. Database migrations run at startup, and the connectors
keep their logins. Installs upgrading from an older `<project>_data` Docker volume
migrate automatically into `${CELINE_DATA_DIR:-./data}` when started with `./setup.sh`
or `setup.bat`. If you run `docker compose` directly, run `./scripts/migrate-volume.sh`
once before `docker compose up -d`: it stops the running containers, copies the volume
into `${CELINE_DATA_DIR:-./data}`, checks `celine.db`, and leaves the old volume intact
until you remove it with `docker volume rm <project>_data`.

Before a migration changes a database, the app copies the file beside it as
`<file>.pre-<schema version>.bak` and keeps the last three. When a migration fails, the
app ends its start with one line that names the step and that copy
(`docker compose logs celine`), and the database is as it was before the step. To go
back to the release before the update:

```sh
docker compose stop celine
docker compose run --rm --no-deps celine sh -c 'cd /data/app && rm -f celine.db-wal celine.db-shm && cp celine.db.pre-<N>.bak celine.db'
# CELINE_TAG=<the release before, e.g. v2.1.0> in .env, then
docker compose pull && docker compose up -d --no-build
```

A service address saved in Settings, Features wins over its `CELINE_*_URL`. Older
versions saved every service's address at once, the variable's value too. Migration 0024
drops a saved address only when it equals its variable, so the variable applies again.
A saved address that differs from the compose's stays until you press Use the default
on that service in Settings, Features.

### Announcing a restart

A script on the host can post a restart notice on the Intercom so every running agent
sees it. Create a token in Settings, Security, API tokens (it is shown once); a message
sent with it comes from `system:<name>`.

```sh
curl -fsS -X POST https://celine.example.net/api/intercom -H "Authorization: Bearer $CELINE_TOKEN" -H "Content-Type: application/json" -d '{"to": "all", "text": "The app restarts for an update now.", "until": "15 min"}'
```

`until` (a time like `04:00` or a span like `15 min`) makes it an announcement: every
turn that starts before then sees it.

## What the compose file does

| Setting | Why |
|---|---|
| `CELINE_DATA_DIR` (default `./data`) | Each service mounts only its own host folder under `./data/`. Entrypoints hand each mountpoint to UID 1000 at start and drop privileges before running the service. |
| `depends_on: celine: service_healthy` | Services that read `keys-public/` start once the app is healthy, after `keys.ensure()` has written every verifier file. `docker compose ps` lists running services; `docker compose ps -a` lists all of them. |
| `keys-public/<service>` mounted `:ro` | Each box, connector and SearXNG mounts only its own subdirectory of `./data/keys-public/` read-only at `/etc/celine-keys/<service>`. |
| `CELINE_PUBLISH` | Where the app's port is published. Default `127.0.0.1:8766`, this machine only. `8766` or `<address>:8766` opens it to the network. |
| `CELINE_TRUSTED_PROXIES` | The reverse proxy's addresses or networks, comma separated. Only these may forward the client's address. Default: none. |
| `CELINE_LOGIN=on`, `CELINE_HEALTH_PORT=8765` (in the image) | The login is always on in the container. The health check asks port 8765 on the container's loopback, which nothing outside can reach. |
| `CELINE_METRICS_PORT=8772` (in the image) | Prometheus numbers at `GET /metrics` on their own port, loopback only. See Monitoring. |
| `CELINE_IMAGES`, `CELINE_TAG` | Where the images come from and which tag. Default: `ghcr.io/lumiwastaken/celine-net` and `latest`. |
| `TZ` | The time zone of the containers beside the app, default UTC: the clock in the agent's shellbox and browser, the hour of the shellbox's daily reset and the connectors' dates. The app's own zone is the one chosen in Settings, General; set `TZ` to the same. |
| `CELINE_ALLOWED_HOSTS` | More host names or addresses the app answers at, comma separated, without a port. A page opened at one of them reads and writes like one at the app's own address. Default: none. |
| `logging` (every service) | Docker's `json-file` log, at most three files of 10 MB each per service. |
| `extra_hosts: host.docker.internal` (`celine`) | The machine itself by name, so a model server that runs on it has the address `http://host.docker.internal:<its port>`. |
| `CELINE_SHELL_URL`, `CELINE_BROWSER_URL`, `CELINE_SEARXNG_URL` | Where the app reaches the shellbox, the browser and SearXNG. Each one fills its service's address until you save that address in Settings, Features (`var/settings/services.toml`, one service at a time); a change here then reaches every address you never saved. It calls the boxes with `keys/shell.key` and `keys/browser.key`. |
| `/etc/celine-keys/shellbox/shellbox-llm.key` (`SHELLBOX_LLM_KEY_FILE`) | The model proxy's key, shared between the app and the shellbox (with `SHELLBOX_LLM_URL`, `http://celine:8766/llm`): the agent's CLIs call its models with it. Distinct from provider keys. |

## Shellbox

Your agent's terminals live in `shellbox`, a Debian container that is its own to play in.
The agent is the user `celine` there (UID and GID 1000), with passwordless sudo, so it
can install anything with apt. If `/home/celine` (`./data/shellbox`) belongs to another
user (a fresh bind mount, a home disk, a restored folder), `shellboxd` makes `celine`
its owner when it starts and records that in its log. `shellbox/shellboxd.py` runs as
root, so nothing the agent does can stop it. It writes in the agent's home as the
agent's user (so files there belong to `celine`), keeps the agent's terminals as tmux
sessions that run as that user, and gives the app a small API with `keys/shell.key` as
the bearer token. The box mounts `./data/keys-public/shellbox` read-only at
`/etc/celine-keys/shellbox` and reads the key's sha256 from `SHELLBOX_KEY_HASH_FILE`
(`/etc/celine-keys/shellbox/shell.hash`): `celine` has sudo inside the box, so the raw
`shell.key` stays in `./data/app/keys/`.

Calls: `/run`, `/wait` (follows the latest run in a terminal as `/run` follows its own), `/type`, `/stop`, `/read`, `/control` (your Stop, Pause, Resume, Close), `/keys` (your own keystrokes), `/view` and `/log` (live and raw bytes), `/file` (the agent's files, byte ranges too), `/forward` (a raw tunnel to a port in the shellbox, for the agent's shares), `/code/*` (the coding agent's sessions), `/status`, and `/health` (no key; the compose health check asks it).

The agent's coding agent (the `code` skill) is opencode's headless server, the pinned release
binary in the image, started by shellboxd as the agent's user on `127.0.0.1:4096` and restarted when
it exits (its output in `/var/lib/shellbox/opencode.log`). Its password lives in the agent's
home (`~/.config/opencode/server.password`, made at the first boot, kept across
resets); the app never holds it, shellboxd proxies `/code/*` to it. Its config, `~/.config/opencode/opencode.json`, is written at every boot, and again when a session starts on a model the proxy added since (opencode then restarts on it): one
provider, `celine`, on the app's model proxy with every model the proxy offers, each with
the context and output limit the proxy reports (`context_length`, `max_output_tokens`;
the output a quarter of the context when it names none). The agent's own settings go in
`~/.config/opencode/opencode.jsonc`, which opencode reads after it and the box never
writes again. The config also names REA (`rea mcp`) as an MCP server. Every `/code/*`
error carries opencode's own status and words, or what the box saw (no answer on the
port, the server's exit code), with the log's path. The backend is one module in `shellbox/agents/`; `CODING_AGENT` names it (default `opencode`).

Every terminal's output is logged in the box as it comes, in
`/var/lib/shellbox/logs/<id>.raw`: root's, outside its `/tmp`, moved aside and gzipped
past 64 MB, never deleted. Each command the agent runs leaves `/var/lib/shellbox/cmd/<id>.start`,
`.log` and `.exit`. The app follows the listing every 5 s
(`server/celine/terminals/sync.py`) for the Terminals page and copies the new bytes of
each terminal's log into `app/terminals/<id>.raw`, gzipped when the terminal ends. It
deletes none of them: the page shows a terminal's whole history, after a reset too.
Your own terminals (New terminal there) run as celine in the agent's home, named after you and
with a prompt that says so.

- Only the agent's home, `/home/celine` on `./data/shellbox`, is kept. pip and
  npm install into `~/.local` there. Everything else is the image.
- None of the app's data is in there: no archive, no notebook, no keys, no login.
- It keeps Docker's default capabilities and allows setuid, because sudo needs both.
  `mem_limit`, `pids_limit` and `cpus` keep it from taking the machine down; `/tmp` is
  a 2 GB tmpfs that counts against its memory.
- Its own network: the app reaches it; the connectors and the search engine do not. The internet and your LAN are open to it.
  If it can do without them, `internal: true` is the recommended setting: uncomment it under `networks: shellbox` (and
  `browser`) in the compose file: the box then reaches only the app, so a web page or message
  that tricked the agent into running a command cannot reach your LAN or the internet from there. The agent can no
  longer install packages or fetch pages from the shellbox then.

Every morning the shellbox goes back to a fresh image: recreating the container throws
away everything outside the agent's home. The `shellbox-manager` service does it, inside the
stack, so the host needs nothing: at 04:00 (in `TZ`) it runs `docker compose up -d
--force-recreate --no-deps shellbox` on the stack folder (mounted read-only) through the
Docker socket. It holds the Docker socket (root on the host), so it has no network and
runs nothing but that. The agent's next result in a terminal says the shellbox was reset. A
restart, a crash, or `sudo reboot` inside the box keeps the container as it was; only
the recreate resets it. `docker compose logs shellbox-manager` shows what each morning
did.

Morning snapshots of the agent's home are opt-in: `SHELLBOX_SNAPSHOT_KEEP_DAYS` defaults
to `0`, which turns morning snapshots off and creates no `shellbox-snapshots` folder.
When `SHELLBOX_SNAPSHOT_KEEP_DAYS` is set to a positive number of days, `shellbox-manager`
mounts `/home/celine`'s host folder read-only before each reset and writes one folder per
day in `SHELLBOX_SNAPSHOTS` or `./data/shellbox-snapshots/<date>` (hardlinking unchanged
files to the previous day with `cp -al` and pruning snapshots older than
`SHELLBOX_SNAPSHOT_KEEP_DAYS` days).

The agent's home's size: `SHELLBOX_HOME_GB` gives it a hard cap (default 50 GB),
`SHELLBOX_HOME_SOFT_GB` a soft one (default 90% of the hard cap). The box measures that home every 10 minutes;
past either cap, the agent's next result says so and asks the agent to clean up or ask for more room,
and past the hard cap the box takes no more uploads. What the agent writes from its own
shell does not pass through the box's daemon: only the disk image described in the next paragraph stops that.

A hard limit, optionally: `./data/shellbox` is already a host bind mount
(`SHELLBOX_HOME` defaults to `${CELINE_DATA_DIR:-./data}/shellbox`), so no edit to
`docker-compose.yml` is needed to back it with an ext4 disk image of `SHELLBOX_HOME_GB`
(`$SHELLBOX_HOME.img`, mounted by `/etc/fstab`). From the stack folder, run
`docker compose stop shellbox browser`, `sudo shellbox/home-disk.sh` (creates the disk,
moves existing files in, adds the `/etc/fstab` line and mounts it), then
`docker compose up -d shellbox browser`. Run `sudo shellbox/home-disk.sh` again after
raising `SHELLBOX_HOME_GB`: the disk grows in place; shrinking is by hand. The folder
under the disk is made immutable (`chattr +i`): if the disk ever fails to mount,
`shellbox` and `browser` exit immediately (their entrypoints cannot own or write
`/home/celine`) while the host disk stays untouched and the rest of the stack keeps
running.

### Agent CLIs

The image carries opencode, and `agent` (shellbox/agent.py), which runs it headless on
one task (and runs the `cli` sub-agents), REA (`rea-agents`, pinned: the `rea` CLI and its
MCP server, which opencode's config names) and the Anatomy skill in `/opt/skills/anatomy`
(Chromium for its checks). opencode, and any CLI it installs, calls the agent's models through the app's model proxy,
`/llm/v1/chat/completions` and `/llm/v1/models` (server/celine/api/llm_proxy.py):
shellboxd puts `OPENAI_BASE_URL` and `OPENAI_API_KEY`
into the agent's terminals from `SHELLBOX_LLM_URL` and `SHELLBOX_LLM_KEY_FILE` (`/etc/celine-keys/shellbox/shellbox-llm.key`). The proxy opens every
model in Settings that can chat and has its key (`settings/agent_models.py`), and holds the
provider keys itself. Every call takes its slot in the app's model queue in the
`shellbox` lane at background priority. The key works only on /llm/v1; /api does not
accept it, so the box cannot reach the guard or approval routes. While the agent is frozen, the
proxy answers 403.

### Environment

The two boxes read these; the compose file sets the ones it names, `.env` the ones with a
`${}` there.

| Name | Default | What |
|---|---|---|
| `BROWSER_KEY_HASH_FILE` | `/etc/browser/key.hash` | the sha256 of `keys/browser.key` (`/etc/celine-keys/browser/browser.hash` in compose) |
| `BROWSER_PORT` | `8771` | the port browserd listens on |
| `SHELLBOX_KEY_HASH_FILE` | `/etc/shellbox/key.hash` | the sha256 of `keys/shell.key` (`/etc/celine-keys/shellbox/shell.hash` in compose) |
| `SHELLBOX_LLM_KEY_FILE` | `/etc/shellbox/llm.key` | the model proxy's key (`/etc/celine-keys/shellbox/shellbox-llm.key` in compose) |
| `SHELLBOX_LLM_URL` | none | the app's model proxy the agent's terminals call (`OPENAI_BASE_URL`) |
| `SHELLBOX_HOME_GB` | `50` | the hard size limit of the agent's home in GB: above it uploads are refused |
| `SHELLBOX_HOME_SOFT_GB` | 90% of the hard cap | past it the agent is told to clean up |
| `SHELLBOX_RESET_AT` | `04:00` | the hour of the morning reset, HH:MM in `TZ` |
| `SHELLBOX_SNAPSHOT_KEEP_DAYS` | `0` | days morning snapshots of the agent's home are kept (`0` disables snapshots) |

## Browser

Your agent's browser lives in `browser`, a Debian box with Brave. `browser/run.sh` gives
`/home/celine` to `celine`, drops root privileges via `setpriv`, and keeps
`browser/browserd.py` running; browserd starts Xvnc (the screen, whose page is
1440x900) and Brave on it, drives Brave over the DevTools protocol on the box's own
loopback, and gives the app a small API with `keys/browser.key` as the bearer token. The
box holds only its sha256 at `BROWSER_KEY_HASH_FILE` (`/etc/celine-keys/browser/browser.hash`,
mounted read-only from `./data/keys-public/browser`).

Calls: `POST /do` (one action in a named tab, or a restart), `POST /control` (Take control, Return control, restart), `GET /status`, `GET /health` (no key).

- Everything after the initial ownership handoff runs as `celine` (UID 1000, matching
  `shellbox`) with `./data/shellbox` mounted at `/home/celine`: the profile is
  `~/.browser`, downloads land in `~/Downloads`, where the shellbox sees them. With a
  custom `SHELLBOX_HOME` (see Shellbox), mount that folder here too.
- The agent's extensions: every folder in `~/.browser-extensions` with a `manifest.json`; each
  start loads them. A broken one hangs Brave's start, so the second launch goes without
  them, and the agent's next result says so.
- `seccomp:unconfined`, because Brave's own sandbox needs user namespaces, which
  Docker's seccomp profile blocks; nobody has a shell in this box. Keep Docker's default
  AppArmor profile: where unprivileged user namespaces are restricted (Ubuntu 24.04),
  that profile is what lets Brave make them.
- 3 GB, 2 CPUs, 1024 processes; `/tmp` is a 1 GB tmpfs inside that.
- When Brave or Xvnc dies or stops answering, browserd exits; `run.sh` starts it again
  a second later, and kills a browserd whose `/health` stays silent for 10 s. Every start
  reopens the agent's tabs at their last addresses (`~/.browser/celine-tabs.json`;
  persistent tabs only); the agent's next result says so.
- Its own network: only the app reaches it, no port is published. The internet and the
  LAN are open to it. The shellbox's morning reset leaves it running.
- The browser page's live view: the app relays Xvnc (port 5900 on that network, no
  password, since only the app is on it) to noVNC in the page. Xvnc takes keys, mouse
  and pasted text only while you have taken the browser.

## Web search (SearXNG)

Your agent's `web` skill searches through a private [SearXNG](https://docs.searxng.org)
(service `searxng`): a metasearch engine that asks the public engines on your agent's behalf,
with no API keys, no account and no cookies. Pages are fetched by the app container
itself and the text is extracted locally (trafilatura, pypdf).

`./config/searxng/settings.yml` and `./config/searxng/limiter.toml` are the templates:
at start, `celine` fills `server.secret_key` into `keys-public/searxng/settings.yml` and
copies `keys-public/searxng/limiter.toml` beside it. SearXNG mounts `./data/keys-public/searxng`
read-only at `/etc/celine-keys/searxng` with `SEARXNG_SETTINGS_PATH=/etc/celine-keys/searxng/settings.yml`.
In it: `formats: [html, json]` (the app reads json), `limiter: false` (one client), no
image proxy, 3.5 s per engine and 7 s at most. The service runs as `977:977` with
`FORCE_OWNERSHIP: "false"`, `cap_drop: [ALL]` and `no-new-privileges:true`.

Settings, Tools shows Web as down after a search that failed, with what SearXNG answered
or why nothing did; the next search that answers clears it. Nothing asks SearXNG on a
timer. Failed searches count in `celine_tool_calls_total` (Monitoring).

The app reaches it as `http://searxng:8080` (`CELINE_SEARXNG_URL`). `CELINE_SEARXNG_URL` fills
the address until you save that address in Settings, Features, Web; without it the
address is `http://127.0.0.1:8888`. A saved address that differs from the variable is
named with it when SearXNG does not answer.

**Privacy.** What leaves the stack depends on where your models run. With local
models only, web search is the one feature that sends something out. With a cloud
provider in any role, that provider sees what the role reads: for Chat, the persona,
the agent's notes, archive excerpts (other people's messages too), email, shell output and
screenshots; for the other roles, the text or image each one is given. OpenRouter
requests carry `data_collection: "deny"` unless you change it, and each OpenRouter model
can ask for zero data retention (Settings, Models). Keep archive content local by
giving Chat and Embeddings local models.

Vector Notebook (Settings, Features) is optional and off until turned on. It sends live
note sections to the configured Embeddings model and stores their vectors in
`var/notebook/.index.db` on this machine; version history and deleted notes are never
indexed. It needs no provider of its own: with no Embeddings model picked, nothing is
embedded. The first model of the Embeddings role owns the index fingerprint; a later
endpoint may build or search it only while its vectors match (a failover), and a change on
the first model rebuilds it. The feature row shows indexing progress and readiness; the
index is not used until its first full pass finished. When ready, it powers semantic
matching in `notebook__search`.

A search query goes (through SearXNG) to the public engines, and `web__read_page` gets
the page from its server with a User-Agent that names Celine (the app) as a self-hosted
personal assistant. Your agent is told never to put names, numbers or message text from the chat archive, Documents or its
notebook into a query or URL unless you asked it to. Turn it off in Settings, Features
(Web), or for one chat in the side panel's Tools tab. `web__read_page` refuses
anything but public http(s): `file://`, loopback, private LAN ranges, link-local, CGNAT
and `.local`-style names are refused, redirects are checked hop by hop, and the address
actually connected to is checked again (DNS rebinding). Limits: 20 s per fetch, 5 MB of
HTML, 25 MB of PDF, 5 redirects.

## Reranker

Archive search (the agent's `find`) orders its best candidates with a cross-encoder,
bge-reranker-v2-m3, served by llama.cpp's `llama-server --reranking`, which speaks the
`/v1/rerank` API the app uses and downloads the model itself.

- **In this stack**, service `reranker`, with the profile `reranker`
  (`COMPOSE_PROFILES=reranker` in `.env`). Without the profile the service does not
  start.
- **First start.** The container downloads `gpustack/bge-reranker-v2-m3-GGUF` (Q8_0,
  about 0.6 GB) from Hugging Face into `./data/reranker/`, then serves it;
  `docker compose ps` shows "starting" meanwhile. To use another file of the model, set
  `RERANKER_MODEL` in `.env` (for example `gpustack/bge-reranker-v2-m3-GGUF:Q4_0`,
  faster on a CPU, slightly less exact) and delete the old file from the folder.
- **In the app.** Settings, Models: add a provider of type llama-server at
  `http://reranker:8080`, then put `bge-reranker-v2-m3` in the Reranking role. With the role
  empty, or the reranker down, search still works and keeps the order of the word search
  and the semantic topic search.
- **CPU or GPU.** The service runs on the CPU. With an NVIDIA GPU and the NVIDIA
  Container Toolkit, start the stack with the GPU file and the same service runs on the
  GPU:

  ```sh
  docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d
  ```

To run it on a GPU machine elsewhere instead, copy the `reranker` service into a
compose file of its own there (a CUDA `ghcr.io/ggml-org/llama.cpp:server-cuda-*` image,
`--reranking`, `--alias bge-reranker-v2-m3`, the nvidia device reservation), leave the
profile out here, publish its port only on a LAN address (llama-server has no key), and
add a llama-server provider at that address in Settings, Models.

## Login

The login is a passkey (recommended), a password or an 8-digit PIN. `CELINE_LOGIN=on`
turns it on (the image does); off is for local runs, and then the server refuses to bind
anything but loopback, so a forgotten setting can never open it to a network.

With the login on and no session, every route answers 404 exactly like an unknown
route: the API, the WebSockets, the app's pages and files. The only exceptions are the
login screen at `/` and the six login calls it makes.

**First start.** With no way to log in yet, the app writes a one-time setup code to
`<data>/setup-code.txt` (mode 600; in the stack `docker compose exec -u celine celine cat
/data/app/setup-code.txt`). The log only says that the code is there, never the code. Open the app, enter the code and pick
a method: add a passkey, set a password (at least 10 characters) or a PIN (exactly 8
digits). Then the screen shows ten recovery codes once: save them. Every restart without
a login writes a new setup code, and the old one stops working.

**The app's address.** The app keeps the address of the browser the setup code was
entered in (`var/settings/address.toml`); Settings, General, Network changes it. Logins, share
links, push and the setup command of the agent's Mac use it, and requests from any other address but
localhost are refused. If no address is saved yet, the app saves it at the next login. Until
then, other addresses can open only the login and setup pages.

**On your network without a domain.** Put `CELINE_PUBLISH=8766` in `.env`, run
`docker compose up -d` again, open `http://<the machine's LAN address>:8766` and enter the
setup code there. Log in with a password or a PIN: passkeys need https or localhost.

**Local development** runs with the login off. To try the login locally, set
`CELINE_LOGIN=on` and open http://localhost:8766. Use `localhost`, not 127.0.0.1.

**Recovery.** On the login screen, "Use a recovery code" takes a code and adds a new
way to log in, any of the three. Each code works once. Settings, Security lists the
passkeys, passwords and PINs, adds and removes them (never the last one; removing one
ends its sessions), and makes new recovery codes (the old ones stop working). Adding or
removing a way to log in, new recovery codes, a new API token, changing the app's address
or Bastet's rules, and turning Guard off for a chat ask you to confirm it is you
(a passkey, your password or your PIN) unless you did in the last 5 minutes; logging in
counts. It also lists the browsers logged in, each with when it logged in and when it
was last seen, and logs out one or every other.

**Stored** (`auth.db`, mode 600): the passkeys' public keys, the passwords and PINs as scrypt hashes, a SHA-256 of each session token with its browser's user agent (trimmed), and the recovery and setup codes as scrypt hashes. **Sessions** end 30 days after last use and 90 days after login; the cookie is `HttpOnly`, `SameSite=Strict`, and `Secure` on https. **Limits.** There are two separate per-address locks. After 5 wrong setup or recovery codes from one client address, code entry is locked for that address for 6 hours. After 5 wrong passwords or PINs from one client address, password and PIN login is locked for that address only, so nobody can lock you out from somewhere else; each further wrong one doubles that lock up to 30 days. A locked kind refuses even the right one from that address, while the other kind still works. Failed logins and failed registrations are also limited separately to 10 per client address in 15 minutes.

## Behind a reverse proxy (https)

Open the app at `https://celine.example.net` and enter the setup code there: the app keeps
that address (Settings, General, Network), and passkeys belong to it.

```sh
# .env
CELINE_PUBLISH=192.168.1.5:8766         # where the proxy reaches the app
CELINE_TRUSTED_PROXIES=192.168.1.2      # the proxy's address (or network, 192.168.1.0/24)
```

The proxy must pass the `Host` header and upgrade WebSockets (`/ws/events`,
`/ws/terminals/*`, `/ws/browser`); Traefik and Caddy do both by default.
Point the router for `celine.example.net` at `http://192.168.1.5:8766`.

The app reads the client's address from `X-Forwarded-For` only when the request comes
from `CELINE_TRUSTED_PROXIES` (used for the login limit and the log). A request from
any other address that carries `X-Forwarded-For`, `Forwarded` or `X-Real-IP` is logged
once as a warning: every client behind that proxy counts as its one address. Behind two
proxies in a row, list both. Changing the public address later means registering the
passkeys again. `[server] allowed_hosts` in `config/celine.toml` (`CELINE_ALLOWED_HOSTS`
in `.env`) adds more host names the app answers at: a request whose `Origin` is its own
`Host`, that host on the list, is taken like one from the app's own address. A request
from any other page is refused with the address to open instead.

The server accepts a request only if its `Origin` and `Host` headers name it. Chat files open in the browser only as pictures, video or audio, in a sandbox; the rest is a download. Your agent's artifact pages (`/api/artifacts/<id>/versions/<n>`) run their scripts in a sandbox with an origin of their own.

## Connectors

The app never talks to Discord or WhatsApp itself. `discord-link` and `wa-link` own the
accounts, keep a journal of everything they learn and serve three doors behind bearer
keys: your agent's read tools (`/mcp`), the journal (`/feed`) and `/admin`. Outside Docker
the app starts each one when its address does not answer (`config/mcp.toml`); the
process keeps running when the app stops. In Docker they are services of their own.

- Keys: the clients file (`CONNECTOR_CLIENTS_FILE`, in Docker
  `/etc/celine-keys/connectors/connector-clients`, mounted read-only from
  `./data/keys-public/connectors/`) lists who may connect, `name:key:role` one per line
  or comma separated. `owner` may change the account and delete chats; `reader` may only
  read (a second app instance). The app uses `keys/connector.key`, which `celine keys`
  writes into `keys-public/connectors/connector-clients` as `live`. The connectors'
  health checks run as `celine` and use the first key in the file.
- Only one process may use a WhatsApp device. wa-link locks its state folder, so a
  second copy on the same folder exits at once. Never run a second copy of the same
  device on another machine either: stop the old one before the new one starts.
- wa-link's limits: `WA_LINK_MEM_LIMIT` in `.env` (default `2g`) is its container's
  memory; `WA_LINK_MAX_MEDIA_MB` (default `100`, the flag `-max-media-mb` outside Docker)
  is the largest attachment it downloads for the app. A larger one is refused before it
  is downloaded, by the size its message names.

## CI

GitHub Actions, `.github/workflows/test.yml`: every push and pull request runs the gates
(the Python tests and ruff, the web build, the WhatsApp connector's tests). When all
three pass on master or on a `v*` tag, the `images` job builds the six images and pushes
them to `ghcr.io/<owner>/celine-net/celine-*`:

| Pushed | Tags |
|---|---|
| master | `latest`, the short commit |
| a `v*` tag | `stable`, the tag as pushed (`v2.1.0`), the short commit |

`CELINE_TAG=stable` keeps a machine on releases, `CELINE_TAG=v2.1.0` on one release;
`CHANGELOG.md` says what each one changed.

When a run fails for a reason outside the code (an outage), run it again: Actions, the
run, "Re-run all jobs". The build needs nothing from the registry, so the machine itself
is the other way: in a checkout of the tag or commit, `docker compose build` then
`docker compose up -d` makes the same images under the same names.

To build one image from the repository root: `docker build -f wa-link/Dockerfile .`.
After changing the dependencies of discord-link, run `uv lock` in `connectors/discord`.

## Monitoring

The app counts turns, tool calls, model calls, Routines runs, the `/llm/v1` proxy,
sub-agents and the guard's decisions (server/celine/metrics.py, names `celine_*`). It
serves them at `GET /metrics` on `CELINE_METRICS_PORT` (8772 in the image; unset
locally: no listener), never on the app's port. It listens on the container's loopback
only, like the health port, so the shellbox and the browser (which share a network with
the app) cannot read it, and a request carrying `X-Forwarded-For`, `Forwarded` or
`X-Real-IP` gets 403 there. To scrape it, run Prometheus (or an exporter) in the app's
network namespace (`network_mode: service:celine`) and point it at `127.0.0.1:8772`.

## When something is wrong

```sh
docker compose ps                                        # each service and its health
docker compose logs --tail 50 celine                     # a start that ended says why in its last line
docker compose run --rm --no-deps celine celine doctor   # config, databases, model servers, sources
```

`celine doctor` prints one line per check and reads only, so it runs beside the app and
while the app's container restarts.

## Logs

`docker compose logs -f celine` shows the app's JSON logs; `docker compose logs -f discord-link wa-link` the connectors'. Health checks run every 30 s (`docker compose ps`).
