# Planet Sync — The Planet Crafter shared-host coordinator

A self-hosted save coordinator for two or more players and any number of shared worlds in Planet Crafter (Steam app `1284190`). It does **not** run a dedicated game server: the player owning the session hosts using Steam's normal multiplayer. Includes automatic launch/exit monitoring for Windows and Linux/Proton.

**Status: experimental.** Game process names and save format vary by game/Proton version. Test with a disposable world before trusting it with substantial progress. The first game session must explicitly save before quitting. This software has not been validated in a live two-PC gameplay session.

## 1. Deploy server (Linux)

```bash
cp .env.example .env
# Set PUBLIC_URL in .env to the server's HTTPS address, so invites print a complete link.
# Optional: set ADMIN_TOKEN, to run admin commands from your own PC as well:
python -c 'import secrets; print(secrets.token_urlsafe(32))'
docker compose up -d --build
docker compose ps
curl http://127.0.0.1:8765/health
```

Put an HTTPS reverse proxy (Nginx in your case) in front of `127.0.0.1:8765`. **Keep the port localhost-only**, restrict admin credentials and protect your `.env`. Set a request body size of at least 100 MiB (e.g. `client_max_body_size 110m;` in Nginx) and raise proxy read timeout as needed. Terminate TLS at Nginx; do not publish the backend port to the Internet. Everything except `/health` and joining requires a player's token. The server stores only hashes of tokens and invite codes. Rate-limit `/join` at the proxy as well, e.g. with Nginx `limit_req`. SQLite and immutable save versions live in `./data`, readable only by the container's user (use `sudo` when copying it). Back up that directory regularly while taking a consistent SQLite snapshot or with the container stopped.

By default the container runs as root with a read-only filesystem. To run it unprivileged, stop it, give your user the data directory, and set the IDs in `.env`:

```bash
docker compose down
sudo chown -R "$(id -u):$(id -g)" data
printf 'APP_UID=%s\nAPP_GID=%s\n' "$(id -u)" "$(id -g)" >> .env
docker compose up -d
```

### Players and invites

Players join with a one-time invite instead of tokens in `.env`:

```bash
docker compose exec planet-sync planet-admin invite
```

This prints a line like `planet-sync join https://tpc.example.com/join/ABCDE-FGHJK`. Send it to the player; it works once, for 24 hours (`--hours` changes that, up to a week). Running it sets up their PC: the client reads their Steam name and Steam ID from Steam, asks them to confirm their in-game name, and saves the token it receives. Nobody copies tokens by hand.

- **A second PC** for an existing player: `planet-admin invite --player NAME`.
- **List players and devices:** `planet-admin players`.
- **Lock someone out:** `planet-admin revoke NAME` signs them out on every device. Their name and history stay; a new invite for them lets them back in.

A mistyped name or a name that's taken doesn't use up the invite.

### Server-side administration

`planet-admin` runs inside the container and works directly on the server's data, so it needs no admin token: access to the server is the credential.

```bash
docker compose exec planet-sync planet-admin --help
docker compose exec planet-sync planet-admin worlds          # with who added them and where they are stored
docker compose exec planet-sync planet-admin recover "Main base"
docker compose exec planet-sync planet-admin rollback "Main base" --to 12
docker compose exec planet-sync planet-admin remove "Main base"
```

The same actions are available from a PC with `admin_token` in its `config.json`: `planet-sync invite`, `players`, `revoke`, `recover`, `rollback` and `remove`.

### Upgrading to 0.4

1. Make sure nobody is hosting, then stop the server and back up its data: `docker compose down && sudo cp -a data data-backup`.
2. Update the code and run `docker compose up -d --build`. On first start the players in `PLAYER_TOKENS_JSON` are imported with their existing tokens, so clients keep working. After that the variable is ignored; delete it from `.env`.
3. Update each client with `uv tool install --force .`. Clients from 0.2 and 0.3 keep working with a 0.4 server.
4. Optional: add `"steam_id"` to each `config.json`, or set the PC up again with an invite for that player. The client then recognizes the player in saves by Steam ID, so a change of Steam name doesn't matter.

### Upgrading from 0.1.x

The server and every client must be upgraded together; old clients get an HTTP 426 "update your client" error.

1. Make sure nobody is hosting (`planet-sync status` shows no host).
2. Stop the server and back up its data: `docker compose down && sudo cp -a data data-backup`.
3. Update the code and run `docker compose up -d --build`. The existing world is kept, with all its versions, and named after the world name in its save.
4. On each PC run `uv tool install --force .`. Leave `world_file` in `config.json`: it tells the client that this local file is the existing shared world. New installs don't need it.

Do not go back to 0.1.x on the same data directory after publishing with 0.2; restore the backup instead.

## 2. Install client (every PC)

Install with [`uv`](https://docs.astral.sh/uv/) (it provides Python 3.11+ itself), then join with the invite link from your administrator:

```bash
# From the project directory on each gaming PC:
uv tool install .
planet-sync join https://tpc.example.com/join/ABCDE-FGHJK
```

Update later with `uv tool install --force .` from an updated project directory.

`join` writes the configuration file, readable only by you because it holds your token:

- Windows: `%USERPROFILE%\.config\planet-sync\config.json`
- Linux: `~/.config/planet-sync/config.json`

It contains `url`, `token`, `steam_id` and **`player_name`, which must be your name as it appears in the save's player record** (case doesn't matter). Steam ID matching takes precedence when `steam_id` is set; the name is the fallback. To set it up by hand instead, start from `config.example.json`. Add `admin_token` only on the administrator's PC. Use `planet-sync paths` on Linux to look for Proton save locations; set `save_dir` if there is ambiguity. Some games installed via Steam Flatpak or custom Proton prefixes need an explicit save directory.

Linux auto-discovery looks through Steam library locations in `steamapps/libraryfolders.vdf`, along with common default locations. The expected subpath is:

```
steamapps/compatdata/1284190/pfx/drive_c/users/steamuser/AppData/LocalLow/MijuGames/Planet Crafter
```

Windows usually uses:

```
%USERPROFILE%\AppData\LocalLow\MijuGames\Planet Crafter
```

**Steam Cloud warning:** Steam Cloud may independently synchronize the same `.json` files. Disable Steam Cloud for Planet Crafter on every PC while using Planet Sync to avoid older cloud copies replacing coordinated versions. Before disabling, make a copy of any saves you care about. Avoid running Planet Crafter outside this launcher for shared worlds.

## 3. Adding a world

Any player can add any number of worlds:

1. Create the world in the game as usual (or use one you already have), save, and quit the game.
2. Run `planet-sync` and choose `n`, or run `planet-sync add`. It lists the saves in your local save folder with their in-game names; choose one and give it a name. The upload does not change your local file.
3. Every other player must join once through normal Steam multiplayer **while you are hosting that world with Planet Sync**. This creates their player record in the save. Until you have saved and exited afterwards, they cannot host that world: the client refuses and releases the lock.

`planet-sync add Custom-1.json --name "Main base"` skips the list.

**Filenames.** The game names saves `Custom-1.json`, `Standard-1.json` and so on, so different worlds often share a filename. The first time you host a world, the client uses the original filename if it is free on your PC, and otherwise the next free number (`Custom-2.json`). It tells you which save to load in the game. The choice is remembered in `local-files.json` next to `config.json`; don't delete that file, or the next session will be stored under a new name.

**Removing a world.** Anyone can add worlds, but only an administrator (with `admin_token` in `config.json`) can remove one, using `planet-sync remove`. A world that is locked by a host cannot be removed. Removal takes it off everyone's list and frees its name; local saves are untouched, and all its versions stay on the server in the directory the command prints. To bring a world back, copy the version you want into your local save folder under an unused filename (e.g. `Custom-5.json`) and run `planet-sync add`.

**Important:** The implementation recognizes save player records as independent JSON objects separated by `|`, `@`, and carriage returns with a `name` string and `host` boolean. It intentionally refuses unrecognized formats or unidentified players instead of corrupting them. Real saves may differ with game version or mods. If you get a player-name error, inspect a *copy* of the save and adjust the client configuration to match the record.

## 4. Regular play

```bash
planet-sync                   # list the worlds, then choose one to host
planet-sync play "Main base"  # host a world directly, by name or list number
planet-sync status            # list the worlds and their hosts
```

- When the chosen world is idle, the launcher claims it, downloads and checks the save, patches the player's `host` flag, takes a local backup, atomically installs the shared save, starts Steam, and watches for the Planet Crafter process to start and exit. **Load the save it names**; only that file is published.
- Each world has its own lock, so different players can host different worlds at the same time.
- When the chosen world is already hosted, the client reports who hosts. Join them manually using the normal Steam UI.
- After the host saves and exits, the launcher uploads the save (with expected version + session fencing) then releases the lock.
- Save on exit is **not automatic in the game**. Use the in-game save button before quitting. If you forget, the client says so, releases the lock, and leaves the shared world as it was.
- `Backup.json` appears to be the game's own autosave: one file, overwritten by whichever world is being played. It cannot be shared. If it is newer than your last save when you quit, the client offers to publish it instead (see section 5) and keeps a copy in `planet-sync-backups`.
- If a world's local file changed since it was last synced (a failed publish, or playing outside this launcher), the client asks before replacing it.
- Uploads are retried for about a minute and a half if the server cannot be reached.
- If something fails before the game starts, the lock is released. If launch detection or upload fails, the lock stays held until you run `planet-sync resume`. Server marks stale after two minutes without heartbeat but will **never automatically reassign it**.

## 5. Recovery and backup

All committed versions are immutable, numbered `00000001.json`, `00000002.json`, etc. They are stored under `data/worlds/<world id>/versions/`, or `data/versions/` for a world that was upgraded from 0.1.x. Old versions are intentionally **never deleted**. Local file replacements are copied to `<save_dir>/planet-sync-backups/` first.

### After a crash or failed upload

If the game, PC, network or launcher failed while you were hosting, close the game and run this **on the same PC**:

```bash
planet-sync resume
```

It publishes what you saved during that session and releases the lock. If you had not saved, it just releases the lock. `planet-sync play` does the same when you choose a world with an unfinished session. Sessions are recorded in `sessions.json` next to `config.json`.

- **Autosave:** if the game's autosave (`Backup.json`) is newer than your last save, or your save was cut off by the crash, the client offers to publish the autosave instead. It only does so if the autosave was written during that session and has the same world seed. The default answer is no, and both files are copied to `planet-sync-backups` first.
- **An administrator already unlocked the world:** `resume` still works if nobody has published since. If someone has, your progress is never published over theirs; the client explains how to add it as a separate world.
- **Giving up the session:** `planet-sync resume --discard` backs up the local save and releases the lock without publishing.

### If the host can't resume

Use this when the host's PC is unavailable, or for sessions started with a client older than 0.3:

1. Check that the previous host's game is closed. Ask them to keep their local save: it may be newer than the server's.
2. Once the lock is stale (no heartbeat for 120 seconds), an administrator with `admin_token` in `config.json` runs `planet-sync recover` and chooses the world. This only unlocks it.
3. If the host can come back soon, let them run `planet-sync resume` before anyone else hosts the world.

### Going back to an older version

An administrator can run `planet-sync rollback`, choose a world and pick an older version. That version is published again as the newest one, so nothing is lost and a rollback can itself be rolled back. A world that is being hosted can't be rolled back.

When restoring a server-side backup, restore the SQLite database and version files together. Do not replace a version file by hand: the recorded hash must match.

## 6. Tests

```bash
uv sync --extra test
uv run pytest -q
```

Tests cover player-specific host rewriting, mutually exclusive claims, version fencing, checksums, authentication, rejection of invalid uploads, migration from 0.1.x, choosing, adding and hosting worlds, and recovering from crashes and lost connections. They don't simulate real game execution or Steam Cloud behavior.

## Known limitations / roadmap

- No native Steam invite orchestration or automatic guest joining; use Steam friend invites manually.
- Windows and Linux process detection depends on the game's executable name. Confirm the process name on both PCs. After the game exits, the launcher waits for the save to stop changing and checks that it is complete.
- Steam IDs come from the player's PC and are not verified with Steam; the invite is what grants access. Duplicate matches fail closed.
- No in-game host handoff. Crash recovery needs the host to run `planet-sync resume`.
- Worlds cannot yet be renamed, and there is no command to restore a removed world.
- Tokens in `config.json` are secrets: anyone with one can act as that player until it is revoked.
- SQLite serializes claims within one server instance. Run **exactly one** backend instance (do not scale replicas without redesign).
- Existing backups are indefinitely retained; monitor free disk space and implement an external backup/retention policy.
- No formal file-size/rate limits at the reverse proxy layer beyond `MAX_SAVE_BYTES` and proxy configuration. Consider IP allow-list or VPN for a private deployment.


## Troubleshooting

- **Game not detected:** while the game is running, run `planet-sync diagnose-processes`.
- **Player name errors:** close the game and run `planet-sync inspect-save`. It reads a local save without changing or uploading it and prints the player names and host flags. If it finds no player records, the save format may have changed; do not edit or publish the save.
- **Save folder not found:** run `planet-sync paths`, then set `save_dir` in `config.json`.
