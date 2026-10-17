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


def running():
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info["name"] or "").lower()
            if name in GAME_NAMES:
                yield proc
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue


def rewrite_host(blob: bytes, player_name: str):
    """Rewrite only top-level host bools in complete pipe-separated JSON player records.

    Refuse if the target isn't present exactly once. Retain all non-player records.
    """
    segments = blob.split(b"|")
    parsed = []
    targets = []
    players = []
    for i, raw in enumerate(segments):
        stripped = raw.strip()
        try:
            obj = json.loads(stripped)
        except (ValueError, UnicodeDecodeError):
            obj = None
        if isinstance(obj, dict) and type(obj.get("host")) is bool:
            if not isinstance(obj.get("name"), str):
                raise RuntimeError("Unrecognized player record without name")
            players.append((i, obj))
            if obj["name"].casefold() == player_name.casefold():
                targets.append(i)
        parsed.append(obj)
    if len(targets) != 1:
        raise RuntimeError(f"Expected exactly one player named {player_name!r}, found {len(targets)}. No save modified. Inspect player names in save.")
    for i, obj in players:
        expected = i == targets[0]
        # Replace only the existing boolean host property; leave IDs/other content unchanged.
        match = list(re.finditer(rb'"host"\s*:\s*(?:true|false)', segments[i]))
        if len(match) != 1:
            raise RuntimeError("Unexpected duplicate/missing host property")
        m = match[0]
        original = segments[i]
        segments[i] = original[:m.start()] + b'"host":' + (b"true" if expected else b"false") + original[m.end():]
    return b"|".join(segments)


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
