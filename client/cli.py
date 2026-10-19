"""Cross-platform opt-in game launcher; safe failures leave host lock held."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

import httpx
import psutil
import typer

app = typer.Typer(help="The Planet Crafter shared-world launcher")
CONFIG = Path.home() / ".config" / "planet-sync" / "config.json"
APPID = "1284190"
GAME_NAMES = ("planet crafter.exe", "planet crafter.x86_64", "planet crafter")
# Linux task comm names are limited to 15 bytes (e.g. "Planet Crafter.").


def cfg():
    if not CONFIG.exists():
        raise RuntimeError(f"Create {CONFIG}; see README.md")
    c = json.loads(CONFIG.read_text())
    if urlparse(c["url"]).scheme != "https" and not c.get("allow_http_for_local_testing", False):
        raise RuntimeError("Use HTTPS or explicit allow_http_for_local_testing")
    if not c.get("player_name") or not c.get("token"):
        raise RuntimeError("player_name and token are required")
    return c


def api(c):
    return httpx.Client(base_url=c["url"].rstrip("/"), headers={"Authorization": "Bearer " + c["token"]}, timeout=45, follow_redirects=False)


def request(client, method, endpoint, **kw):
    r = client.request(method, endpoint, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {endpoint}: HTTP {r.status_code}: {r.text[:500]}")
    return r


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
            if is_game_process(proc.info.get("name"), proc.info.get("exe") or "", proc.info.get("cmdline")):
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


def _json_objects(blob: bytes):
    """Yield (start, end, dict) for top-level JSON objects in game save bytes.

    Planet Crafter separates sections with @ and records with |, but some
    records/sections are separated by bare CR or LF with no pipe. Scan balanced
    JSON objects instead of assuming a particular separator or newline style.
    String literals and escaped quotes are respected; all bytes are retained.
    """
    depth = 0
    start = None
    in_string = False
    escaped = False
    for pos, char in enumerate(blob):
        if depth == 0:
            if char == 123:  # {
                start = pos
                depth = 1
                in_string = False
                escaped = False
            continue
        if in_string:
            if escaped:
                escaped = False
            elif char == 92:  # backslash
                escaped = True
            elif char == 34:  # double quote
                in_string = False
        elif char == 34:
            in_string = True
        elif char == 123:
            depth += 1
        elif char == 125:
            depth -= 1
            if depth == 0:
                end = pos + 1
                try:
                    obj = json.loads(blob[start:end])
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(obj, dict):
                    yield start, end, obj


def player_records(blob: bytes):
    """Return player record byte spans and objects without rewriting the save."""
    return [((start, end), obj) for start, end, obj in _json_objects(blob)
            if type(obj.get("host")) is bool]


def rewrite_host(blob: bytes, player_name: str):
    """Flip player host flags only; all other bytes stay unchanged."""
    players = player_records(blob)
    if any(not isinstance(obj.get("name"), str) for _, obj in players):
        raise RuntimeError("Unrecognized player record without name")
    targets = [span for span, obj in players if obj["name"].casefold() == player_name.casefold()]
    if len(targets) != 1:
        names = [obj["name"] for _, obj in players]
        raise RuntimeError(
            f"Expected exactly one player named {player_name!r}, found {len(targets)}. "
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
def inspect_save():
    """Read-only inspection of player names and host flags in configured world."""
    c = cfg()
    if not c.get("world_file"):
        raise typer.BadParameter("Set world_file in config.json")
    path = save_directory(c) / c["world_file"]
    if not path.is_file():
        raise typer.BadParameter(f"Save not found: {path}")
    blob = path.read_bytes()
    players = player_records(blob)
    typer.echo(f"Save: {path}, bytes={len(blob)}, player records={len(players)}")
    typer.echo(f"Configured player_name: {c['player_name']!r}")
    for _, player in players:
        typer.echo(f"Player name={player.get('name')!r} host={player['host']}")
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
            time.sleep(3)
            return
        time.sleep(2)
    raise RuntimeError("Could not detect game process; session remains locked for manual recovery")


def heartbeat_loop(c, session, stop):
    with api(c) as client:
        while not stop.wait(20):
            try:
                request(client, "POST", "/heartbeat", json={"session": session})
            except Exception as exc:
                typer.echo(f"WARNING: Heartbeat failed: {exc}", err=True)


@app.command()
def status():
    c = cfg()
    with api(c) as client:
        typer.echo(json.dumps(request(client, "GET", "/status").json(), indent=2))


@app.command()
def paths():
    for p in game_paths():
        typer.echo(f"{'FOUND' if p.is_dir() else 'missing'}: {p}")


@app.command()
def play():
    """Claim, download, launch, monitor, publish, and release. No automatic takeover."""
    c = cfg()
    directory = save_directory(c)
    if list(running()):
        raise typer.BadParameter("Planet Crafter already running: close it before synchronization")
    with api(c) as client:
        state = request(client, "GET", "/status").json()
        if state["host"]:
            typer.echo(f"World is hosted by {state['host']}. Join them via Steam; no local save was touched.")
            return
        claim = request(client, "POST", "/claim").json()
        session = claim["session"]
        base = claim["version"]
        stop = threading.Event()
        thread = threading.Thread(target=heartbeat_loop, args=(c, session, stop), daemon=True)
        thread.start()
        committed = False
        try:
            if base:
                response = request(client, "GET", "/save")
                raw = response.content
                if hashlib.sha256(raw).hexdigest() != response.headers["X-Save-SHA256"]:
                    raise RuntimeError("Downloaded SHA256 mismatch")
                patched = rewrite_host(raw, c["player_name"])
                path = directory / claim["filename"]
                backup(path)
                atomic_save(path, patched)
                typer.echo(f"Installed shared world v{base}: {path}")
            else:
                typer.echo("First session: create a NEW world in the game. After saving, set its filename in config.json as world_file.")
                if not c.get("world_file"):
                    raise RuntimeError("Set world_file in config.json to the expected new game filename (e.g. Standard-1.json) before first play")
                path = directory / c["world_file"]
                if path.exists():
                    raise RuntimeError("Initial world file already exists! Back it up and move it out before starting a NEW world")
            launch(c)
            wait_game()
            if not path.is_file():
                raise RuntimeError(f"Save not found: {path}. Did you explicitly save in the game?")
            raw = path.read_bytes()
            # Validate local host identity before publishing, without changing original.
            rewrite_host(raw, c["player_name"])
            answer = request(client, "POST", "/save", content=raw, headers={"X-Session": session, "X-Base-Version": str(base), "X-Filename": path.name, "Content-Type": "application/octet-stream"}).json()
            typer.echo(f"Published version {answer['version']} ({answer['sha256'][:12]}...)")
            committed = True
        finally:
            stop.set()
            thread.join(timeout=4)
            if committed:
                request(client, "POST", "/release", json={"session": session})
                typer.echo("Host lock released.")
            else:
                typer.echo("WARNING: Publish not confirmed; lock retained. Keep the local save and contact administrator.", err=True)


@app.command("bootstrap-existing")
def bootstrap_existing():
    """Publish a locally created first-world save, without launching the game.

    Only works while the server is uninitialized (version zero) and unlocked.
    Preserves local data on any failure; server uses normal ownership/version checks.
    """
    c = cfg()
    if list(running()):
        raise typer.BadParameter("Close Planet Crafter before publishing the save")
    filename = c.get("world_file")
    if not filename:
        raise typer.BadParameter("Set world_file in config.json")
    path = save_directory(c) / filename
    if not path.is_file():
        raise typer.BadParameter(f"Save does not exist: {path}")
    raw = path.read_bytes()
    rewrite_host(raw, c["player_name"])
    with api(c) as client:
        state = request(client, "GET", "/status").json()
        if state["version"] or state["host"]:
            raise RuntimeError(f"Server not idle/uninitialized; status: {state}. Never overwrite or steal a session")
        typer.echo(f"Local file: {path} ({len(raw)} bytes). Server version is 0.")
        typer.confirm("Publish this existing world as version 1?", abort=True)
        claim = request(client, "POST", "/claim").json()
        session = claim["session"]
        committed = False
        try:
            answer = request(client, "POST", "/save", content=raw, headers={
                "X-Session": session,
                "X-Base-Version": str(claim["version"]),
                "X-Filename": path.name,
                "Content-Type": "application/octet-stream",
            }).json()
            committed = True
            typer.echo(f"Published version {answer['version']} ({answer['sha256'][:12]}...)")
        finally:
            if committed:
                request(client, "POST", "/release", json={"session": session})
                typer.echo("Host lock released.")
            else:
                typer.echo("WARNING: Publish unconfirmed; lock retained. Local file untouched.", err=True)


@app.command()
def recover():
    """Admin-only stale-session unlock; verify host is truly offline first."""
    c = cfg()
    secret = c.get("admin_token")
    if not secret:
        raise typer.BadParameter("Set admin_token in config.json")
    typer.confirm("Did you verify old host game is CLOSED and preserve its unsynced save?", abort=True)
    with httpx.Client(base_url=c["url"], headers={"Authorization": "Bearer " + secret}) as client:
        typer.echo(request(client, "POST", "/admin/recover").text)


if __name__ == "__main__":
    app()
