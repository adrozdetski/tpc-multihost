## v0.1.4 server hotfix

The v0.1.3 client could parse saves with `@` section separators and bare carriage returns, but the backend still validated uploads by splitting on `|`. This caused HTTP 422 for valid `Custom-1.json` saves. v0.1.4 updates the backend validator. **Rebuild/redeploy the backend** (`docker compose up -d --build`). The client is unchanged from v0.1.3. Existing save data and the SQLite database are preserved by the mounted data volume. If bootstrap previously returned 422, verify `/status` (version should remain 0); the failed client normally retains the host lock. Confirm the game has exited, back up your local save, wait until the lease is stale, and use `planet-sync recover` before retrying `planet-sync bootstrap-existing`. Never recover while another session is running.

# Planet Sync — The Planet Crafter shared-host coordinator

A self-hosted **single-world, two-or-more-player** save coordinator for Planet Crafter (Steam app `1284190`). It does **not** run a dedicated game server: the player owning the session hosts using Steam's normal multiplayer. Includes automatic launch/exit monitoring for Windows and Linux/Proton.

**Status: experimental.** Game process names and save format vary by game/Proton version. Test with a disposable world before trusting it with substantial progress. The first game session must explicitly save before quitting. This software has not been validated in a live two-PC gameplay session.

## 1. Deploy server (Linux)

```bash
cp .env.example .env
python -c 'import secrets; print("\n".join(secrets.token_urlsafe(32) for _ in range(3)))'
# Replace example tokens in .env with three different values.
docker compose up -d --build
docker compose ps
curl http://127.0.0.1:8765/health
```

Put an HTTPS reverse proxy (Nginx in your case) in front of `127.0.0.1:8765`. **Keep the port localhost-only**, restrict admin credentials and protect your `.env`. Set a request body size of at least 100 MiB (e.g. `client_max_body_size 110m;` in Nginx) and raise proxy read timeout as needed. Terminate TLS at Nginx; do not publish the backend port to the Internet. Host status and saves require an individual player's bearer token. Do not expose `/docs` if you do not want a public API schema. SQLite and immutable save versions live in `./data`. Back up that directory regularly while taking a consistent SQLite snapshot or with the container stopped.

## 2. Install client (both PCs)

Python 3.11+ required, with `uv` recommended:

```bash
# From the project directory on each gaming PC:
uv tool install .
# Alternatively, create a venv: uv sync && uv run planet-sync ...
```

Copy `config.example.json` to the file shown below and edit **individually on each machine**:

- Windows: `%USERPROFILE%\.config\planet-sync\config.json`
- Linux: `~/.config/planet-sync/config.json`

Set `url` (HTTPS), `token` (the specific player's token), and **`player_name` exactly as it appears in the save's player record**. The display name is case-insensitive in matching. Each player has their own config. For the first run set `world_file` to the actual filename the game will create (e.g. `Standard-1.json`). Use `planet-sync paths` on Linux to look for Proton save locations; set `save_dir` if there is ambiguity. Some games installed via Steam Flatpak or custom Proton prefixes need an explicit save directory.

Linux auto-discovery looks through Steam library locations in `steamapps/libraryfolders.vdf`, along with common default locations. The expected subpath is:

```
steamapps/compatdata/1284190/pfx/drive_c/users/steamuser/AppData/LocalLow/MijuGames/Planet Crafter
```

Windows usually uses:

```
%USERPROFILE%\AppData\LocalLow\MijuGames\Planet Crafter
```

**Steam Cloud warning:** Steam Cloud may independently synchronize this same `.json` file. Disable Steam Cloud for Planet Crafter on both PCs while using Planet Sync to avoid older cloud copies replacing coordinated versions. Before disabling, make a copy of any saves you care about. Avoid running Planet Crafter outside this launcher for the shared world.

## 3. First-time setup — brand new world

1. Agree which player creates the world first. Check `world_file` is the filename the game will generate. If unsure, launch the game once manually to inspect naming, then exit **without creating the shared world**.
2. Make sure no existing file with that name resides in the save directory. Back up existing saves first; never delete an existing save without backing it up.
3. **Player A:** run `planet-sync play`. A host lock is acquired, then Steam launches the game. Create the new world, using the mode corresponding to `world_file`.
4. **Player A:** save manually in game, then exit the entire game. The client publishes version 1 and releases the lock. If it cannot verify/publish, **it deliberately retains the lock**; do not recover until local data has been preserved.
5. **Player B:** join Player A via normal Steam multiplayer at least once **while A is hosting**. This establishes Player B's player record in the save. Player A must save and exit afterward, publishing the updated save. If Player B tries hosting before their player record exists, the client will refuse to switch host.
6. Once both player records exist, either player can run `planet-sync play` and become host. If the status shows the other person hosting, join through Steam (rather than loading local save as a new host).

**Important:** The implementation recognizes save player records as independent JSON objects separated by `|`, `@`, and carriage returns with a `name` string and `host` boolean. It intentionally refuses unrecognized formats or unidentified players instead of corrupting them. Real saves may differ with game version or mods. If you get a player-name error, inspect a *copy* of the save and adjust the client configuration to match the record.

## 4. Regular play

```bash
planet-sync status
planet-sync play
```

- When the world is idle, the launcher claims the session, downloads and checks the save, patches the player's `host` flag, takes a local backup, atomically installs the shared save, starts Steam, and watches for the Planet Crafter process to start and exit.
- When the world is already hosted, the client reports who hosts. Join them manually using the normal Steam UI.
- After the host saves and exits, the launcher uploads the save (with expected version + session fencing) then releases the lock.
- Save on exit is **not automatic in the game**. Use the in-game save button before quitting.
- If launch detection or upload fails, the lock stays held. Server marks stale after two minutes without heartbeat but will **never automatically reassign it**.

## 5. Recovery and backup

All committed versions are immutable under `data/versions/00000001.json`, `00000002.json`, etc. Old versions are intentionally **never deleted**. Local file replacements are copied to `<save_dir>/planet-sync-backups/` first.

If the host crashes, has networking problems, or the launcher is interrupted:

1. Check that no game instance on either PC is still using the world.
2. If the previous host's local world is newer than the server version, **do not run the next host's launcher yet**. Copy that file to safety and decide whether to preserve/publish it manually. Server-side recovery alone cannot recover unsynced progress.
3. After the lock becomes stale (heartbeat older than 120 seconds), an administrator may unlock it using `planet-sync recover`, with `admin_token` configured for that administrator only.
4. A restored server-side backup must include a matching SQLite database and version files. Do not manually replace only the newest version file: hashes and version metadata must remain consistent.

`recover` only unlocks the lease; it does not upload a local save. If upload failed but the game save is intact, prefer to resolve networking and retry publication (a future enhancement is a dedicated `resume` command). **In v0.1 a failed publishing session requires administrator-guided intervention before resuming; no automatic unsafe overwrite is provided.**

## 6. Tests

```bash
uv sync --extra test
uv run pytest -q
```

Tests cover player-specific host rewriting, mutually exclusive claims, version fencing, checksums, authentication and rejection of invalid uploads. They don't simulate real game execution or Steam Cloud behavior.

## Known limitations / roadmap

- No native Steam invite orchestration or automatic guest joining; use Steam friend invites manually.
- Windows and Linux process detection depends on the game's executable name. Confirm the process name on both PCs. Game could terminate before save flush; launcher waits three seconds after process exit.
- Player identity matches saved `name`, not Steam ID. This is intentional until tested against real sample saves; duplicate names fail closed.
- No automatic crash recovery, upload retry, detached session recovery, or in-game host handoff.
- Single-world only. Tokens are configured through environment variables; treat them as secrets.
- SQLite serializes claims within one server instance. Run **exactly one** backend instance (do not scale replicas without redesign).
- Existing backups are indefinitely retained; monitor free disk space and implement an external backup/retention policy.
- No formal file-size/rate limits at the reverse proxy layer beyond `MAX_SAVE_BYTES` and proxy configuration. Consider IP allow-list or VPN for a private deployment.


## v0.1.1 Linux/Proton detection fix and existing-save recovery

Linux may truncate `Planet Crafter.exe` to `Planet Crafter.` in the kernel process
name. The launcher now recognizes this and offers `planet-sync diagnose-processes`
for inspecting running game processes. **Do not publish a save while the game is
running.**

If the first attempted launch already created `Custom-1.json` but timed out before
publishing, recover it without starting a new world:

1. Exit the game completely. Back up `Custom-1.json` to a safe folder.
2. Run `planet-sync status` and confirm `version` is `0`. Ensure neither player is
   currently hosting and the older client's heartbeat has become stale (usually
   at least 120 seconds after the failed attempt).
3. Use `planet-sync recover` with the administrator token, **only after** verifying
   the prior host has stopped and the save is preserved. The recovery endpoint
   refuses to unlock a session with a live heartbeat.
4. Verify your `world_file`, `save_dir`, and `player_name` settings. Run
   `planet-sync bootstrap-existing` and confirm the prompt. This uploads the
   existing local save as v1 without launching Steam or modifying the file.
5. Verify `planet-sync status` reports version 1, an empty host, and the expected
   filename. Run `planet-sync play` for future sessions.

If the host-player name does not exist in the game's player records, the bootstrap
command will refuse the upload rather than guessing. **Do not delete your save.**

## v0.1.2 — Save parsing compatibility

The game save is **not** one JSON document: it contains JSON objects separated by `|` and sections delimited by `@`, often with CRLF line endings. The previous `rewrite_host()` stripped whitespace but not the `@` marker, causing valid player records to be silently skipped and leading to `Expected exactly one player ... found 0`. This version tolerates section markers and UTF-8 BOMs, keeping all other save bytes unchanged. It also reports parsed names if a match fails.

For troubleshooting, close the game, ensure `world_file` and `save_dir` point to the correct existing world, and run `planet-sync inspect-save`. This reads the local file without editing or uploading it, and prints the player names/host flags (do not share other details from the file publicly). If it still reports 0 player records, the real save format may have changed; **do not manually edit or publish** until the format is identified.

To update the installed client from the project root: `uv tool install --force .`. The server does not require an update for this fix. If a previous failed session left the backend locked, first verify the game is closed and preserve your local save, then use the documented administrator recovery command before `bootstrap-existing`.

### v0.1.3 parsing fix

Real saves may use **bare carriage returns (`\r`)** separating JSON objects,
including player records which do not end with a pipe. Earlier parser versions
returned `player records=0`. v0.1.3 locates complete JSON objects using a
balanced-braces scanner and preserves original bytes when changing host flags.
Run `planet-sync inspect-save` before `bootstrap-existing`. The included fixture
is a small sample world save for a regression test; do not use it as a new world.
