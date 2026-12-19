"""Cross-platform opt-in game launcher; safe failures leave host lock held."""
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlparse

import httpx
import psutil
import typer

from server.saveformat import FILENAME_PATTERN, display_name, is_complete, player_records, world_seed

# Never print local variables in tracebacks: they include the player's token.
app = typer.Typer(help="The Planet Crafter shared-world launcher", pretty_exceptions_show_locals=False)
CONFIG = Path.home() / ".config" / "planet-sync" / "config.json"
# Which local file holds which shared world: {world id: filename}.
LOCAL_FILES = CONFIG.with_name("local-files.json")
# Sessions hosted from this PC that still hold their lock.
SESSIONS = CONFIG.with_name("sessions.json")
# The server's ID for a world migrated from the old single-world version.
LEGACY_ID = "default"
APPID = "1284190"
# The game's rolling autosave, overwritten by whichever world is being played.
AUTOSAVE = "Backup.json"
SETTLE_SECONDS = 3
RETRY_DELAYS = (2, 5, 10, 20, 30, 30)
GAME_NAMES = ("planet crafter.exe", "planet crafter.x86_64", "planet crafter")
# Linux task comm names are limited to 15 bytes (e.g. "Planet Crafter.").


def cfg():
    if not CONFIG.exists():
        raise RuntimeError("Not set up yet. Ask your server's administrator for an invite, then run: planet-sync join <invite link>")
    if sys.platform != "win32" and CONFIG.stat().st_mode & 0o077:
        CONFIG.chmod(0o600)
        typer.echo(f"Note: {CONFIG} contains your token and was readable by other users; permissions set to 600.", err=True)
    c = json.loads(CONFIG.read_text(encoding="utf-8"))
    if urlparse(c["url"]).scheme != "https" and not c.get("allow_http_for_local_testing", False):
        raise RuntimeError("Use HTTPS or explicit allow_http_for_local_testing")
    if not c.get("player_name") or not c.get("token"):
        raise RuntimeError("player_name and token are required")
    return c


def api(c, token=None):
    return httpx.Client(base_url=c["url"].rstrip("/"), headers={"Authorization": "Bearer " + (token or c["token"])}, timeout=45, follow_redirects=False)


def request(client, method, endpoint, **kw):
    r = client.request(method, endpoint, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {endpoint}: HTTP {r.status_code}: {r.text[:500]}")
    return r


def request_with_retry(client, method, endpoint, **kw):
    """Retry connection failures and gateway errors. Returns (response, whether it was retried).

    A failed attempt may still have reached the server, so a 409 can mean that
    it worked. It is returned instead of raised, for the caller to interpret.
    """
    for attempt, delay in enumerate((*RETRY_DELAYS, None)):
        try:
            r = client.request(method, endpoint, **kw)
            problem = f"HTTP {r.status_code}" if r.status_code in (502, 503, 504) else None
        except httpx.TransportError as exc:
            problem = str(exc) or type(exc).__name__
        if problem is None:
            if r.status_code >= 400 and r.status_code != 409:
                raise RuntimeError(f"{method} {endpoint}: HTTP {r.status_code}: {r.text[:500]}")
            return r, attempt > 0
        if delay is None:
            raise RuntimeError(f"{method} {endpoint} failed after {attempt + 1} attempts: {problem}")
        typer.echo(f"Server not reachable ({problem}); retrying in {delay} seconds...", err=True)
        time.sleep(delay)


def publish(client, world_id, session, base, blob):
    """Upload the next version and return its number."""
    endpoint = f"/worlds/{world_id}/save"
    r, _ = request_with_retry(client, "POST", endpoint, content=blob, headers={"X-Session": session, "X-Base-Version": str(base), "Content-Type": "application/octet-stream"})
    if r.status_code == 409:
        # Perhaps an earlier attempt, or an earlier run, was stored and only its reply was lost.
        current = next((w for w in request(client, "GET", "/worlds").json() if w["id"] == world_id), {})
        if current.get("version") != base + 1 or current.get("sha256") != hashlib.sha256(blob).hexdigest():
            raise RuntimeError(f"POST {endpoint}: HTTP 409: {r.text[:500]}")
    return base + 1


def release(client, world_id, session):
    # A 409 after a retry means that we no longer hold the lock, which is the goal.
    r, retried = request_with_retry(client, "POST", f"/worlds/{world_id}/release", json={"session": session})
    if r.status_code == 409 and not retried:
        typer.echo("The lock had already been released by an administrator.")
        return
    typer.echo("Host lock released.")


def game_paths():
    if sys.platform == "win32":
        return [Path.home() / "AppData/LocalLow/MijuGames/Planet Crafter"]
    libraries = [Path.home() / ".local/share/Steam", Path.home() / ".steam/steam"]
    # Steam's compatdata directory can be located in any Steam library.
    for root in list(libraries):
        vdf = root / "steamapps/libraryfolders.vdf"
        if vdf.is_file():
            try:
                libraries += [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^\"]+)"', vdf.read_text())]
            except OSError:
                pass
    candidates = []
    for root in libraries:
        candidates.append(root / f"steamapps/compatdata/{APPID}/pfx/drive_c/users/steamuser/AppData/LocalLow/MijuGames/Planet Crafter")
    return list(dict.fromkeys(candidates))


def save_directory(c):
    if c.get("save_dir"):
        p = Path(c["save_dir"]).expanduser()
    else:
        found = [p for p in game_paths() if p.is_dir()]
        if len(found) != 1:
            raise RuntimeError(f"Could not uniquely discover save folder. Set save_dir. Candidates: {game_paths()}")
        p = found[0]
    p.mkdir(parents=True, exist_ok=True)
    return p


def is_game_process(name: str, exe: str = "", cmdline: list[str] | None = None) -> bool:
    """Identify the actual game, not Steam/Proton launcher wrappers.

    Linux /proc/<pid>/comm truncates executable names to 15 bytes. psutil's
    name may therefore be "Planet Crafter." instead of "Planet Crafter.exe".
    """
    name = (name or "").casefold()
    if name in GAME_NAMES or name == "planet crafter." or name.startswith("planet crafter.exe"[:15]):
        return True
    for candidate in (exe, (cmdline or [""])[0] if cmdline else ""):
        basename = candidate.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        if basename in GAME_NAMES:
            return True
    return False


def running():
    for proc in psutil.process_iter(["name", "exe", "cmdline"]):
        try:
            # A game started by launch_command is our child and lingers as a zombie after exit.
            if is_game_process(proc.info.get("name"), proc.info.get("exe") or "", proc.info.get("cmdline")) and proc.status() != psutil.STATUS_ZOMBIE:
                yield proc
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue


@app.command("diagnose-processes")
def diagnose_processes():
    """Show candidate game processes while Planet Crafter is running."""
    found = False
    for proc in psutil.process_iter(["name", "exe", "cmdline"]):
        try:
            info = proc.info
            haystack = " ".join([info.get("name") or "", info.get("exe") or "", " ".join(info.get("cmdline") or [])]).casefold()
            if "crafter" in haystack or is_game_process(info.get("name"), info.get("exe") or "", info.get("cmdline")):
                found = True
                typer.echo(f"PID={proc.pid} detected={is_game_process(info.get('name'), info.get('exe') or '', info.get('cmdline'))} name={info.get('name')!r} exe={info.get('exe')!r} cmdline={info.get('cmdline')!r}")
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    if not found:
        typer.echo("No candidate game processes found. Start the game and run this command again.")


def take_host(c, blob: bytes):
    """Make this PC's player the host of a save."""
    return rewrite_host(blob, c["player_name"], c.get("steam_id"))


def rewrite_host(blob: bytes, player_name: str, steam_id: str | None = None):
    """Flip player host flags only; all other bytes stay unchanged.

    The player record's id is its Steam ID, which survives a change of Steam
    name. The name is the fallback, e.g. for configs without a Steam ID.
    """
    players = player_records(blob)
    if any(not isinstance(obj.get("name"), str) for _, obj in players):
        raise RuntimeError("Unrecognized player record without name")
    targets = [span for span, obj in players if steam_id and str(obj.get("id")) == steam_id]
    if not targets:
        targets = [span for span, obj in players if obj["name"].casefold() == player_name.casefold()]
    if len(targets) != 1:
        names = [obj["name"] for _, obj in players]
        raise RuntimeError(
            f"Expected exactly one player named {player_name!r}{' or with your Steam ID' if steam_id else ''}, found {len(targets)}. "
            f"Parsed player names: {names!r}. No save modified. "
            "Run 'planet-sync inspect-save' to diagnose the selected file."
        )
    patches = []
    for (start, end), obj in players:
        expected = (start, end) == targets[0]
        record = blob[start:end]
        matches = list(re.finditer(rb'"host"\s*:\s*(?:true|false)(?![A-Za-z])', record))
        if len(matches) != 1:
            raise RuntimeError("Unexpected duplicate/missing host property; no save modified")
        match = matches[0]
        value = b'true' if expected else b'false'
        old = record[match.start():match.end()]
        prefix = old[:old.index(b':') + 1]
        whitespace = old[old.index(b':') + 1:len(old) - (4 if old.endswith(b'true') else 5)]
        patches.append((start + match.start(), start + match.end(), prefix + whitespace + value))
    result = bytearray(blob)
    for start, end, replacement in reversed(patches):
        result[start:end] = replacement
    return bytes(result)


@app.command("inspect-save")
def inspect_save(file: str = typer.Argument(None, help="Save filename, e.g. Custom-1.json. Omit to choose from a list.")):
    """Read-only inspection of player names and host flags in a local save."""
    c = cfg()
    path = choose_local_save(save_directory(c), file)
    blob = path.read_bytes()
    players = player_records(blob)
    typer.echo(f"Save: {path}, name={display_name(blob)!r}, bytes={len(blob)}, player records={len(players)}")
    typer.echo(f"Configured player_name: {c['player_name']!r}, steam_id: {c.get('steam_id')!r}")
    for _, player in players:
        you = "  <- your Steam ID" if c.get("steam_id") and str(player.get("id")) == c["steam_id"] else ""
        typer.echo(f"Player name={player.get('name')!r} host={player['host']}{you}")
    if not players:
        typer.echo("No player records parsed. Save format may differ; do not attempt host switching.")


def atomic_save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".planet-sync.tmp")
    with tmp.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def backup(path):
    if path.exists():
        backup_dir = path.parent / "planet-sync-backups"
        backup_dir.mkdir(exist_ok=True)
        dest = backup_dir / f"{path.stem}-{int(time.time())}-{hashlib.sha256(path.read_bytes()).hexdigest()[:10]}.json"
        shutil.copy2(path, dest)
        typer.echo(f"Local backup: {dest}")


def printable(text):
    """Strip control characters from names before echoing them to the terminal."""
    return "".join(ch for ch in text if ch.isprintable())


def known_files():
    """{world ID: {"file": filename, "sha256": digest when last in sync, or None}}"""
    known = json.loads(LOCAL_FILES.read_text(encoding="utf-8")) if LOCAL_FILES.exists() else {}
    # 0.2.0 stored only the filename.
    return {k: {"file": v, "sha256": None} if isinstance(v, str) else v for k, v in known.items()}


def local_files(c, worlds):
    """Map world ID -> local filename, for worlds still present on the server."""
    known = {k: v["file"] for k, v in known_files().items()}
    for w in worlds:
        # Before 0.2 the one shared world was always stored under the server's filename.
        if w["id"] == LEGACY_ID and c.get("world_file") == w["filename"]:
            known.setdefault(LEGACY_ID, w["filename"])
    return {w["id"]: known[w["id"]] for w in worlds if w["id"] in known and not is_autosave(known[w["id"]])}


def remember_local_file(world_id, filename, blob):
    """Record where a world is stored here, and the content that the server also has."""
    known = known_files()
    known[world_id] = {"file": filename, "sha256": hashlib.sha256(blob).hexdigest()}
    atomic_save(LOCAL_FILES, json.dumps(known, indent=2).encode())


def is_autosave(filename):
    return filename.casefold() == AUTOSAVE.casefold()


def free_filename(directory, wanted, taken):
    """Return wanted, or the next free '<stem>-<n>.json', so no unrelated save is overwritten."""
    taken = {name.casefold() for name in (*taken, AUTOSAVE)} | {p.name.casefold() for p in directory.iterdir()}
    match = re.fullmatch(r"(.+)-(\d+)", Path(wanted).stem)
    stem, number = (match[1], int(match[2])) if match else (Path(wanted).stem, 1)
    candidate = wanted
    while candidate.casefold() in taken:
        number += 1
        candidate = f"{stem}-{number}.json"
    return candidate


def local_path(c, directory, world, worlds):
    """Where this world lives on this PC, choosing an unused filename the first time."""
    files = local_files(c, worlds)
    filename = files.get(world["id"])
    if not filename:
        if not re.fullmatch(FILENAME_PATTERN, world["filename"]):
            raise RuntimeError(f"Server sent an unsafe filename: {world['filename']!r}")
        filename = free_filename(directory, world["filename"], files.values())
    return directory / filename


def choose(prompt, count, extra=()):
    """Prompt until the answer is 1..count (returned as a zero-based index) or one of extra."""
    while True:
        answer = typer.prompt(prompt).strip().casefold()
        if answer in extra:
            return answer
        if answer.isdecimal() and 1 <= int(answer) <= count:
            return int(answer) - 1
        typer.echo("Not one of the listed choices.")


def choose_local_save(directory, file=None, blocked=None):
    """Resolve a save by filename, or list the save folder and ask. blocked: {filename: why it cannot be chosen}."""
    blocked = {k.casefold(): v for k, v in (blocked or {}).items()}
    if file:
        path = directory / file
        if path.parent != directory or not path.is_file():
            raise RuntimeError(f"No save named {file!r} in {directory}")
        if path.name.casefold() in blocked:
            raise RuntimeError(f"Cannot use {path.name}: {blocked[path.name.casefold()]}")
        return path
    saves = []
    typer.echo(f"Local saves in {directory}:")
    for path in sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        blob = path.read_bytes()
        players = [printable(str(obj.get("name"))) for _, obj in player_records(blob)]
        if not players:
            continue  # not a game save
        label = f"{path.name:<20} {printable(display_name(blob) or '?'):<24} {local_time(path.stat().st_mtime)}  players: {', '.join(players)}"
        if path.name.casefold() in blocked:
            typer.echo(f"   -  {label}  [{blocked[path.name.casefold()]}]")
        else:
            saves.append(path)
            typer.echo(f"  {len(saves):>2}) {label}")
    if not saves:
        raise RuntimeError("No saves available to choose. Create one in the game, save, and quit first")
    answer = choose("Choose a save (q to cancel)", len(saves), extra=("q",))
    if answer == "q":
        raise typer.Abort()
    return saves[answer]


def local_time(timestamp):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp))


def show_worlds(worlds):
    unfinished = unfinished_sessions()
    for number, w in enumerate(worlds, 1):
        state = f"hosted by {w['host']}" + (" (STALE: no recent heartbeat)" if w["stale"] else "") if w["host"] else "idle"
        if w["id"] in unfinished:
            state += " [unfinished session on this PC]"
        typer.echo(f"  {number:>2}) {printable(w['name']):<24} v{w['version']:<4} saved {local_time(w['updated'])}  {printable(state)}")


def pick_world(worlds, wanted=None):
    """Find a world by name or list number. With no request, use the only world or ask."""
    if not worlds:
        raise RuntimeError("The server has no worlds yet. Add one with 'planet-sync add'")
    if wanted is None:
        if len(worlds) == 1:
            return worlds[0]
        show_worlds(worlds)
        answer = choose("Choose a world (q to cancel)", len(worlds), extra=("q",))
        if answer == "q":
            raise typer.Abort()
        return worlds[answer]
    for w in worlds:
        if w["name"].casefold() == wanted.strip().casefold():
            return w
    if wanted.isdecimal() and 1 <= int(wanted) <= len(worlds):
        return worlds[int(wanted) - 1]
    raise RuntimeError(f"No world {wanted!r}. Available: {', '.join(printable(w['name']) for w in worlds)}")


def launch(c):
    if c.get("launch_command"):
        subprocess.Popen(c["launch_command"], shell=False)
    elif sys.platform == "win32":
        os.startfile(f"steam://rungameid/{APPID}")  # noqa: S606
    else:
        subprocess.Popen(["steam", f"steam://rungameid/{APPID}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_game():
    typer.echo("Waiting for game process to start (up to 180 seconds)...")
    until = time.monotonic() + 180
    while time.monotonic() < until:
        if list(running()):
            typer.echo("Game detected. Monitoring until exit...")
            while list(running()):
                time.sleep(3)
            return
        time.sleep(2)
    raise RuntimeError("Could not detect the game process. If the game is running, finish playing first")


def settled_save(path, check_complete):
    """Read the save once it has stopped changing and, if asked, is complete."""
    previous = None
    for _ in range(10):
        try:
            blob = path.read_bytes()
        except OSError:  # missing, or still locked by the game on Windows
            blob = None
        if blob is not None and blob == previous and (is_complete(blob) or not check_complete):
            return blob
        previous = blob
        time.sleep(SETTLE_SECONDS)
    if previous is None:
        raise RuntimeError(f"Save not found or unreadable: {path}. Did you explicitly save in the game?")
    raise RuntimeError(f"{path} is still changing or incomplete; not publishing it")


def offer_autosave(c, path, raw, pending):
    """Return the save to publish: raw, or the game's autosave if it has later progress and the player wants it.

    raw is None when the world's own file is unusable. The autosave is one file
    shared by every world, so it must be shown to come from this one.
    """
    autosave = path.with_name(AUTOSAVE)
    if not autosave.is_file():
        return raw
    written = autosave.stat().st_mtime
    if written < pending["started"] or (raw is not None and written <= path.stat().st_mtime):
        return raw
    backup(autosave)
    blob = settled_save(autosave, pending["complete"])
    name = printable(display_name(blob) or "?")
    if not autosave_matches(c, path, blob, pending):
        typer.echo(f"WARNING: The game autosaved {name!r} at {local_time(written)}, later than {path.name}, but it can't be shown to be this world. It was only copied.", err=True)
        return raw
    last = f"your last save was at {local_time(path.stat().st_mtime)}" if raw is not None else f"{path.name} itself is unusable"
    typer.echo(f"The game autosaved {name!r} at {local_time(written)}; {last}.")
    try:
        wanted = typer.confirm("Publish the autosave instead?", default=False)
    except typer.Abort:
        wanted = False
    if not wanted:
        return raw
    backup(path)
    atomic_save(path, blob)
    return blob


def autosave_matches(c, path, blob, pending):
    seed = world_seed(blob)
    if not seed or seed != pending["seed"]:
        return False
    for other in path.parent.glob("*.json"):
        # A copy of this world has the same seed; if it was also played, we can't tell them apart.
        if other != path and not is_autosave(other.name) and other.stat().st_mtime >= pending["started"] and world_seed(other.read_bytes()) == seed:
            return False
    try:
        return take_host(c, blob) == blob
    except RuntimeError:
        return False


def unfinished_sessions():
    """{world ID: session hosted from this PC whose lock has not been released}"""
    return json.loads(SESSIONS.read_text(encoding="utf-8")) if SESSIONS.exists() else {}


def record_session(world_id, pending):
    """Store a session so that 'resume' can finish it after a crash, or forget it if pending is None."""
    known = unfinished_sessions()
    known.pop(world_id, None)
    if pending:
        known[world_id] = pending
    atomic_save(SESSIONS, json.dumps(known, indent=2).encode())


def this_process():
    return [os.getpid(), psutil.Process().create_time()]


def still_active(pending):
    """Whether another planet-sync process on this PC is still running the session."""
    pid, created = pending["process"]
    try:
        return pid != os.getpid() and abs(psutil.Process(pid).create_time() - created) < 1
    except psutil.Error:
        return False


@contextmanager
def holding_lock(c, client, world_id, pending):
    """Send heartbeats, then release the lock if the block says that is safe."""
    stop = threading.Event()
    thread = threading.Thread(target=heartbeat_loop, args=(c, f"/worlds/{world_id}", pending["session"], stop), daemon=True)
    thread.start()
    lock = SimpleNamespace(safe_to_release=False)
    try:
        yield lock
    finally:
        stop.set()
        thread.join(timeout=4)
        if lock.safe_to_release:
            release(client, world_id, pending["session"])
            record_session(world_id, None)
        else:
            typer.echo("WARNING: Publish not confirmed; lock retained. Keep the local save, close the game, and run 'planet-sync resume'.", err=True)


def publish_progress(c, client, world, path, pending):
    """Publish what was saved during the session, if anything. The lock must be held."""
    try:
        raw, problem = settled_save(path, pending["complete"]), None
    except RuntimeError as exc:
        raw, problem = None, exc
    try:
        raw = offer_autosave(c, path, raw, pending)
    except (OSError, RuntimeError) as exc:  # must not stop the real save from being published
        typer.echo(f"WARNING: Could not use the game's autosave: {exc}", err=True)
    if raw is None:
        raise problem
    if hashlib.sha256(raw).hexdigest() == pending["installed"]:
        typer.echo(f"WARNING: {path.name} was not saved during this session, so there is nothing to publish. The shared world stays at version {pending['base']}.", err=True)
        return
    # Validate local host identity before publishing, without changing original.
    take_host(c, raw)
    version = publish(client, world["id"], pending["session"], pending["base"], raw)
    typer.echo(f"Published version {version}.")
    remember_local_file(world["id"], path.name, raw)


def finish_session(c, client, world, pending, discard=False):
    """Publish (or discard) and release a session that an earlier run on this PC left open."""
    if still_active(pending):
        raise RuntimeError("Another planet-sync on this PC is still running that session")
    path = save_directory(c) / pending["file"]
    name = printable(world["name"])
    r, _ = request_with_retry(client, "POST", f"/worlds/{world['id']}/heartbeat", json={"session": pending["session"]})
    if r.status_code == 409:  # an administrator unlocked the world
        current = next((w for w in request(client, "GET", "/worlds").json() if w["id"] == world["id"]), world)
        if pending["installed"] is None or discard:
            record_session(world["id"], None)
            typer.echo(f"{name} was already unlocked. Nothing was published.")
            return
        if current["version"] == pending["base"] + 1 and path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == current["sha256"]:
            remember_local_file(world["id"], path.name, path.read_bytes())
            record_session(world["id"], None)
            typer.echo(f"{name} was already published as version {current['version']}.")
            return
        if current["version"] != pending["base"]:
            backup(path)
            record_session(world["id"], None)
            raise RuntimeError(
                f"{name} was unlocked and has moved on from version {pending['base']} to {current['version']}, so your progress can't be published over it. "
                f"To keep it as a separate world, copy {path.name} to an unused filename in the same folder and run 'planet-sync add'")
        if current["host"]:
            raise RuntimeError(f"{name} was unlocked and is now hosted by {current['host']}. Your save was not touched; run 'planet-sync resume' again when they finish")
        claim = request(client, "POST", f"/worlds/{world['id']}/claim").json()
        pending = {**pending, "session": claim["session"]}
        if claim["version"] != pending["base"]:
            release(client, world["id"], pending["session"])
            raise RuntimeError(f"{name} changed just now; run 'planet-sync resume' again")
    pending = {**pending, "process": this_process()}
    record_session(world["id"], pending)
    with holding_lock(c, client, world["id"], pending) as lock:
        if discard:
            backup(path)
            typer.echo(f"Nothing was published. {name} stays at the server's version.")
        elif pending["installed"] is None:
            typer.echo("The game had not been started, so there is nothing to publish.")
        else:
            publish_progress(c, client, world, path, pending)
        lock.safe_to_release = True


def confirm_replacing_unsynced(world, path):
    """Ask before hosting replaces a local save that changed since it was last in sync."""
    synced = known_files().get(world["id"], {}).get("sha256")
    if not synced or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() == synced:
        return
    typer.echo(
        f"WARNING: {path.name} changed on this PC ({local_time(path.stat().st_mtime)}) since it was last synced, so it may contain progress "
        f"that the server does not have. Hosting replaces it with version {world['version']} from the server, saved {local_time(world['updated'])}. "
        "Your copy would be moved to planet-sync-backups.", err=True)
    typer.confirm("Replace it?", abort=True)


def heartbeat_loop(c, endpoint, session, stop):
    with api(c) as client:
        while not stop.wait(20):
            try:
                request(client, "POST", f"{endpoint}/heartbeat", json={"session": session})
            except Exception as exc:
                typer.echo(f"WARNING: Heartbeat failed: {exc}", err=True)


@app.callback(invoke_without_command=True)
def menu(ctx: typer.Context):
    """Choose a shared world to host, or add one of your saves. Runs when no command is given."""
    if ctx.invoked_subcommand:
        return
    c = cfg()
    with api(c) as client:
        while True:
            worlds = request(client, "GET", "/worlds").json()
            typer.echo("Shared worlds:" if worlds else "The server has no worlds yet.")
            show_worlds(worlds)
            typer.echo("   n) Add one of your local saves\n   q) Quit")
            answer = choose("Choose a world to host", len(worlds), extra=("n", "q"))
            if answer == "q":
                return
            if answer != "n":
                host_world(c, client, worlds[answer], worlds)
                return
            add_world(c, client, worlds)


@app.command()
def status():
    """List the shared worlds and who is hosting them."""
    c = cfg()
    with api(c) as client:
        worlds = request(client, "GET", "/worlds").json()
    if not worlds:
        typer.echo("The server has no worlds yet. Add one with 'planet-sync add'")
    show_worlds(worlds)


@app.command()
def paths():
    """Show where this PC's save folder was looked for."""
    for p in game_paths():
        typer.echo(f"{'FOUND' if p.is_dir() else 'missing'}: {p}")


@app.command()
def play(world: str = typer.Argument(None, help="World name or list number. Omit to choose.")):
    """Claim, download, launch, monitor, publish, and release. No automatic takeover."""
    c = cfg()
    with api(c) as client:
        worlds = request(client, "GET", "/worlds").json()
        host_world(c, client, pick_world(worlds, world), worlds)


def require_game_closed():
    if list(running()):
        raise RuntimeError("Planet Crafter is running: close it first")


def host_world(c, client, world, worlds):
    directory = save_directory(c)
    require_game_closed()
    pending = unfinished_sessions().get(world["id"])
    if pending:
        typer.echo(f"Your last session of {printable(world['name'])} on this PC was not finished. Finishing it first.")
        finish_session(c, client, world, pending)
        typer.echo("Run planet-sync again to host it.")
        return
    if world["host"]:
        typer.echo(f"{printable(world['name'])} is hosted by {world['host']}. Join them via Steam; no local save was touched.")
        return
    path = local_path(c, directory, world, worlds)
    confirm_replacing_unsynced(world, path)
    claim = request(client, "POST", f"/worlds/{world['id']}/claim").json()
    base = claim["version"]
    # "installed" stays None until the shared save is in place: until then, the file is not this session's.
    pending = {"session": claim["session"], "base": base, "file": path.name, "installed": None, "process": this_process()}
    with holding_lock(c, client, world["id"], pending) as lock:
        # Until the game starts there is no progress to lose, so failures release the lock.
        lock.safe_to_release = True
        record_session(world["id"], pending)
        response = request(client, "GET", f"/worlds/{world['id']}/save")
        raw = response.content
        if hashlib.sha256(raw).hexdigest() != response.headers["X-Save-SHA256"]:
            raise RuntimeError("Downloaded SHA256 mismatch")
        # Fails if this player has never joined the world, before touching local files.
        patched = take_host(c, raw)
        backup(path)
        atomic_save(path, patched)
        remember_local_file(world["id"], path.name, patched)
        # If the game itself no longer ends saves as expected, don't hold that against new ones.
        pending.update(installed=hashlib.sha256(patched).hexdigest(), complete=is_complete(patched), seed=world_seed(patched), started=time.time())
        record_session(world["id"], pending)
        typer.echo(f"Installed {printable(world['name'])} v{base}: {path}")
        typer.echo(f"In the game, load the save stored as {path.stem!r} (world name {printable(display_name(patched) or '?')!r}).")
        lock.safe_to_release = False
        try:
            launch(c)
        except OSError:
            lock.safe_to_release = True
            raise
        wait_game()
        publish_progress(c, client, world, path, pending)
        lock.safe_to_release = True


@app.command()
def resume(
    world: str = typer.Argument(None, help="World name. Omit to choose if there are several."),
    discard: bool = typer.Option(False, "--discard", help="Release the lock without publishing. The local save is backed up."),
):
    """Finish a session after a crash or failed upload: publish its save and release the lock."""
    c = cfg()
    require_game_closed()
    pending = unfinished_sessions()
    if not pending:
        typer.echo("No unfinished session on this PC.")
        return
    with api(c) as client:
        worlds = request(client, "GET", "/worlds").json()
        for gone in pending.keys() - {w["id"] for w in worlds}:
            typer.echo(f"The world stored in {pending[gone]['file']} is no longer on the server; forgetting its session. The file was not touched.")
            record_session(gone, None)
        worlds = [w for w in worlds if w["id"] in pending]
        if not worlds:
            return
        target = pick_world(worlds, world)
        if discard:
            typer.confirm(f"Release {printable(target['name'])!r} WITHOUT publishing your last session?", abort=True)
        finish_session(c, client, target, pending[target["id"]], discard)


@app.command()
def add(
    file: str = typer.Argument(None, help="Save filename, e.g. Custom-1.json. Omit to choose from a list."),
    name: str = typer.Option(None, help="Name shown to other players. Omit to be asked."),
):
    """Share one of your local saves as a new world on the server."""
    c = cfg()
    with api(c) as client:
        add_world(c, client, request(client, "GET", "/worlds").json(), file, name)


def add_world(c, client, worlds, file=None, name=None):
    require_game_closed()
    names = {w["id"]: w["name"] for w in worlds}
    blocked = {filename: f"already shared as {printable(names[world_id])!r}" for world_id, filename in local_files(c, worlds).items()}
    blocked[AUTOSAVE] = "the game's autosave, which it overwrites with any world"
    path = choose_local_save(save_directory(c), file, blocked)
    raw = path.read_bytes()
    take_host(c, raw)  # only checks that this player is in the save
    if not is_complete(raw):
        typer.confirm(f"{path.name} does not end like a complete save. Continue anyway?", abort=True)
    if name is None:
        name = typer.prompt("World name", default=printable(display_name(raw) or path.stem))
    typer.confirm(f"Upload {path.name} ({len(raw)} bytes) as {name!r} for all players?", abort=True)
    # The server accepts only plain filenames; this PC keeps using the original one.
    filename = path.name
    if not re.fullmatch(FILENAME_PATTERN, filename):
        filename = (re.sub(r"[^a-zA-Z0-9_-]+", "-", path.stem)[:80].strip("-") or "World") + ".json"
    world = request(client, "POST", "/worlds", content=raw, params={"name": name, "filename": filename}, headers={"Content-Type": "application/octet-stream"}).json()
    remember_local_file(world["id"], path.name, raw)
    typer.echo(f"Added {printable(world['name'])} as version 1. The local file was not changed.")


def steam_config_dirs():
    if sys.platform == "win32":
        dirs = []
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                dirs.append(Path(winreg.QueryValueEx(key, "SteamPath")[0]))
        except OSError:
            pass
        dirs.append(Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam")
    else:
        dirs = [Path.home() / ".steam/steam", Path.home() / ".local/share/Steam", Path.home() / ".var/app/com.valvesoftware.Steam/.local/share/Steam"]
    return [d / "config" for d in dirs]


def steam_accounts():
    """[(Steam ID, Steam name)] of accounts that have signed in on this PC, most recent first."""
    accounts = {}
    for directory in steam_config_dirs():
        try:
            text = (directory / "loginusers.vdf").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for steam_id, body in re.findall(r'"(7656119\d{10})"\s*\{([^{}]*)\}', text):
            fields = {k.casefold(): v for k, v in re.findall(r'"(\w+)"\s+"([^"]*)"', body)}
            rank = (fields.get("mostrecent") == "1", int(fields.get("timestamp", "0") or 0))
            if fields.get("personaname"):
                accounts[steam_id] = (rank, fields["personaname"])
    return [(steam_id, name) for steam_id, (_, name) in sorted(accounts.items(), key=lambda item: item[1][0], reverse=True)]


def parse_invite(link):
    match = re.fullmatch(r"(https?://[^/\s]+(?:/[^\s]*?)?)/join/([A-Za-z0-9-]{10,12})/?", link.strip())
    if not match:
        raise RuntimeError("That is not an invite link. It looks like https://your-server/join/ABCDE-FGHJK")
    return match[1], match[2]


@app.command()
def join(
    link: str = typer.Argument(..., help="The invite link from your server's administrator."),
    name: str = typer.Option(None, help="Your in-game player name. Omit to use your Steam name."),
    allow_http: bool = typer.Option(False, "--allow-http", hidden=True, help="For local testing only."),
):
    """Set up this PC with an invite: creates your token and config.json."""
    url, code = parse_invite(link)
    if urlparse(url).scheme != "https" and not allow_http:
        raise RuntimeError("The invite link must start with https://")
    existing = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    if existing.get("token"):
        typer.confirm(f"This PC is already set up for {existing.get('url')}. Replace that setup?", abort=True)
    accounts = steam_accounts()
    steam_id = None
    if len(accounts) > 1:
        typer.echo("Steam accounts on this PC:")
        for number, (_, persona) in enumerate(accounts, 1):
            typer.echo(f"  {number}) {printable(persona)}")
        accounts = [accounts[choose("Which one do you play with?", len(accounts))]]
    if accounts:
        steam_id, persona = accounts[0]
        typer.echo(f"Steam account: {printable(persona)}")
    else:
        persona = None
        typer.echo("No Steam account found on this PC; players will be matched by name only.", err=True)
    if name is None:
        name = typer.prompt("Your in-game player name", default=persona) if persona else typer.prompt("Your in-game player name")
    with httpx.Client(base_url=url, timeout=45, follow_redirects=False) as client:
        result = request(client, "POST", "/join", json={"code": code, "name": name, "steam_id": steam_id, "device": platform.node()}).json()
    config = {**existing, "url": url, "token": result["token"], "player_name": name, "steam_id": steam_id}
    config.pop("allow_http_for_local_testing", None)
    if allow_http:
        config["allow_http_for_local_testing"] = True
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_name(CONFIG.name + ".tmp")
    tmp.unlink(missing_ok=True)
    # Readable only by this user from the start: it holds the token.
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)
    tmp.replace(CONFIG)
    typer.echo(f"Joined as {printable(result['player'])}. Run 'planet-sync' to see the shared worlds.")


@app.command()
def invite(
    player: str = typer.Option(None, help="Add a device for this existing player instead of a new player."),
    hours: int = typer.Option(24, help="How long the invite can be used."),
):
    """Admin-only: create a one-time invite link for a new player or device."""
    c = cfg()
    with api(c, admin_secret(c)) as client:
        result = request(client, "POST", "/admin/invites", json={"player": player, "hours": hours}).json()
    who = f"another device for {result['player']}" if result["player"] else "a new player"
    typer.echo(f"Invite for {who}, usable once until {local_time(result['expires'])}:\n\n  planet-sync join {c['url'].rstrip('/')}/join/{result['code']}\n")


@app.command()
def players():
    """Admin-only: list players and their devices."""
    c = cfg()
    with api(c, admin_secret(c)) as client:
        rows = request(client, "GET", "/admin/players").json()
    for row in rows:
        state = f"revoked {local_time(row['revoked'])}" if row["revoked"] else f"{row['devices']} device(s), last seen {local_time(row['last_seen']) if row['last_seen'] else 'never'}"
        typer.echo(f"  {printable(row['name']):<24} {row['steam_id'] or 'no Steam ID':<18} {state}")


@app.command()
def revoke(name: str):
    """Admin-only: sign a player out on every device. A new invite for them lets them back in."""
    c = cfg()
    secret = admin_secret(c)
    typer.confirm(f"Revoke all of {name}'s devices?", abort=True)
    with api(c, secret) as client:
        request(client, "DELETE", f"/admin/players/{quote(name, safe='')}")
    typer.echo(f"Revoked {name}.")


def admin_secret(c):
    if not c.get("admin_token"):
        raise RuntimeError("This is an admin command: set admin_token in config.json")
    return c["admin_token"]


@app.command()
def remove(world: str = typer.Argument(None, help="World name or list number. Omit to choose.")):
    """Admin-only: take a world off the server's list. Its saved versions stay on the server's disk."""
    c = cfg()
    secret = admin_secret(c)
    with api(c) as client:
        target = pick_world(request(client, "GET", "/worlds").json(), world)
    name = printable(target["name"])
    if target["host"]:
        raise RuntimeError(f"{name} is locked by {target['host']}. Wait for them to finish, or use 'planet-sync recover' if the lock is stale")
    typer.confirm(f"Remove {name!r} (v{target['version']}) for all players?", abort=True)
    with api(c, secret) as client:
        answer = request(client, "DELETE", f"/worlds/{target['id']}").json()
    typer.echo(f"Removed {name}. Its versions remain on the server in data/{answer['versions']}; local saves were not touched.")


@app.command()
def rollback(
    world: str = typer.Argument(None, help="World name or list number. Omit to choose."),
    to: int = typer.Option(None, help="Version to go back to. Omit to choose from a list."),
):
    """Admin-only: make an older version the current one. Every version is kept."""
    c = cfg()
    secret = admin_secret(c)
    with api(c) as client:
        target = pick_world(request(client, "GET", "/worlds").json(), world)
        name = printable(target["name"])
        if target["host"]:
            raise RuntimeError(f"{name} is locked by {target['host']}. Wait for them to finish, or use 'planet-sync recover' if the lock is stale")
        versions = [v for v in request(client, "GET", f"/worlds/{target['id']}/versions").json() if v["version"] != target["version"]]
    if not versions:
        raise RuntimeError(f"{name} has no older versions")
    if to is None:
        typer.echo(f"{name} is at version {target['version']}, saved {local_time(target['updated'])}. Older versions:")
        for v in versions[:20]:
            typer.echo(f"  v{v['version']:<4} {local_time(v['saved'])}  {v['size']:>9} bytes")
        if len(versions) > 20:
            typer.echo(f"  ... and {len(versions) - 20} older")
        to = typer.prompt("Version to go back to", type=int)
    if to not in [v["version"] for v in versions]:
        raise RuntimeError(f"{name} has no older version {to}")
    typer.confirm(f"Make version {to} of {name!r} the current one for all players?", abort=True)
    with api(c, secret) as client:
        result = request(client, "POST", f"/worlds/{target['id']}/rollback", json={"version": to, "current": target["version"]}).json()
    typer.echo(f"{name} is now at version {result['version']}, a copy of version {to}.")


@app.command()
def recover(world: str = typer.Argument(None, help="World name or list number. Omit to choose.")):
    """Admin-only stale-session unlock; verify host is truly offline first."""
    c = cfg()
    secret = admin_secret(c)
    with api(c) as client:
        target = pick_world(request(client, "GET", "/worlds").json(), world)
    if not target["host"]:
        typer.echo(f"{printable(target['name'])} is not locked.")
        return
    typer.confirm(f"Unlock {printable(target['name'])!r}, held by {target['host']}? Verify their game is CLOSED and preserve its unsynced save first", abort=True)
    with api(c, secret) as client:
        typer.echo(request(client, "POST", f"/worlds/{target['id']}/recover").text)


def main():
    try:
        app()
    except (RuntimeError, OSError, httpx.HTTPError) as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
