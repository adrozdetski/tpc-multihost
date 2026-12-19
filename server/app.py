"""Multi-world coordinator. SQLite transactions fence writers; no automatic lease stealing."""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel

from server.saveformat import FILENAME_PATTERN, display_name, player_records

MAX_BYTES = int(os.environ.get("MAX_SAVE_BYTES", "104857600"))
MAX_NAME = 60
STALE_SECONDS = 120
# The world migrated from a pre-0.2 single-world server. Its versions stay in
# data/versions so that upgrading never moves or rewrites committed saves.
LEGACY_ID = "default"
SCHEMA_VERSION = 2
# Invite codes avoid look-alike characters: 10 of these carry 50 random bits.
CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
STEAM_ID_PATTERN = r"7656119\d{10}"


@asynccontextmanager
async def lifespan(_app):
    with transaction() as conn:  # creates or upgrades the database; refuses bad PLAYER_TOKENS_JSON
        if not conn.execute("SELECT 1 FROM players").fetchone():
            print("Planet Sync has no players yet. Invite one with: docker compose exec planet-sync planet-admin invite", flush=True)
    yield


# API docs are disabled: they would publish the schema without authentication.
app = FastAPI(title="Planet Sync", version="0.4.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def data_dir():
    return Path(os.environ.get("DATA_DIR", "/data"))


def versions_dir(world_id: str):
    if world_id == LEGACY_ID:
        return data_dir() / "versions"
    return data_dir() / "worlds" / world_id / "versions"


def version_path(world_id: str, version: int):
    return versions_dir(world_id) / f"{version:08d}.json"


def table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def create_worlds(conn):
    conn.execute(
        "CREATE TABLE worlds (id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE, "
        "filename TEXT NOT NULL, version INTEGER NOT NULL, sha256 TEXT NOT NULL, created REAL NOT NULL, "
        "updated REAL NOT NULL, host TEXT, session TEXT, heartbeat REAL, started REAL, removed REAL, created_by TEXT)"
    )
    if not table_exists(conn, "world"):
        return
    old = conn.execute("SELECT * FROM world WHERE id=1").fetchone()
    if not old or not old["version"]:
        return
    name, updated = None, time.time()
    try:
        path = version_path(LEGACY_ID, old["version"])
        updated = path.stat().st_mtime
        name = display_name(path.read_bytes())
    except OSError:
        pass  # still migrate the row; downloading reports the missing file
    name = clean_name(name or "") or Path(old["filename"]).stem
    conn.execute(
        "INSERT INTO worlds (id, name, name_key, filename, version, sha256, created, updated, host, session, heartbeat, started) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (LEGACY_ID, name, name.casefold(), old["filename"], old["version"], old["sha256"], updated, updated,
         old["host"], old["session"], old["heartbeat"], old["started"]),
    )


def ensure_schema(conn):
    if conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
        return
    if not table_exists(conn, "worlds"):
        create_worlds(conn)  # new server, or upgrade from 0.1
    elif "created_by" not in [col["name"] for col in conn.execute("PRAGMA table_info(worlds)")]:
        conn.execute("ALTER TABLE worlds ADD COLUMN created_by TEXT")  # upgrade from 0.2/0.3
    conn.execute("CREATE TABLE players (name TEXT PRIMARY KEY, name_key TEXT NOT NULL UNIQUE, steam_id TEXT UNIQUE, created REAL NOT NULL, revoked REAL)")
    # Only hashes of tokens and invite codes are stored.
    conn.execute("CREATE TABLE tokens (hash TEXT PRIMARY KEY, player TEXT NOT NULL REFERENCES players(name), device TEXT NOT NULL, created REAL NOT NULL, last_used REAL)")
    conn.execute("CREATE TABLE invites (hash TEXT PRIMARY KEY, player TEXT, created REAL NOT NULL, expires REAL NOT NULL, used REAL, used_by TEXT)")
    for name, token in env_tokens().items():
        add_player(conn, name)
        conn.execute("INSERT INTO tokens (hash, player, device, created) VALUES (?,?,?,?)", (secret_hash(token), name, "from .env", time.time()))
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@contextmanager
def transaction():
    data_dir().mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir() / "state.sqlite3", timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        ensure_schema(conn)
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def same_secret(given: str, expected: str):
    # compare_digest raises TypeError for non-ASCII str, so compare bytes.
    return hmac.compare_digest(given.encode(), expected.encode())


def usable_token(token):
    return isinstance(token, str) and len(token) >= 24 and not token.startswith("replace-with-")


def secret_hash(secret: str):
    return hashlib.sha256(secret.encode()).hexdigest()


def env_tokens():
    """Players from PLAYER_TOKENS_JSON, the pre-0.4 way to configure them. Read once, when upgrading."""
    try:
        d = json.loads(os.environ.get("PLAYER_TOKENS_JSON") or "{}")
        if not isinstance(d, dict) or not all(usable_token(x) for x in d.values()):
            raise ValueError("tokens must be random and 24+ characters, not the .env.example values")
        if len(set(d.values())) != len(d) or not all(clean_name(name) == name for name in d):
            raise ValueError("duplicate tokens or invalid names")
        return d
    except (ValueError, TypeError) as exc:
        raise RuntimeError(f"Invalid PLAYER_TOKENS_JSON: {exc}") from exc


def player(authorization: str | None):
    """Return the name of the player whose token this is."""
    digest = secret_hash((authorization or "").removeprefix("Bearer "))
    with transaction() as conn:
        row = conn.execute("SELECT tokens.player FROM tokens JOIN players ON players.name = tokens.player "
                           "WHERE tokens.hash=? AND players.revoked IS NULL", (digest,)).fetchone()
        if not row:
            raise HTTPException(401, "Invalid or revoked player token. Ask your administrator for a new invite")
        conn.execute("UPDATE tokens SET last_used=? WHERE hash=?", (time.time(), digest))
        return row["player"]


def admin(authorization: str | None):
    expected = os.environ.get("ADMIN_TOKEN", "")
    token = (authorization or "").removeprefix("Bearer ")
    if not usable_token(expected) or not same_secret(token, expected):
        raise HTTPException(401, "Invalid admin token")


def clean_name(name: str):
    """Trimmed printable name, or None. Names are echoed into other players' terminals."""
    name = name.strip()
    return name if name and len(name) <= MAX_NAME and name.isprintable() else None


def describe(row):
    result = {k: row[k] for k in ("id", "name", "version", "filename", "sha256", "updated", "host", "heartbeat", "started", "created_by")}
    result["stale"] = bool(row["host"] and (not row["heartbeat"] or time.time() - row["heartbeat"] > STALE_SECONDS))
    return result


def find(conn, world_id):
    row = conn.execute("SELECT * FROM worlds WHERE id=? AND removed IS NULL", (world_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Unknown world")
    return row


def owned(conn, world_id, name, session):
    row = find(conn, world_id)
    if row["host"] != name or not same_secret(session, row["session"] or ""):
        raise HTTPException(409, "Not current host/session")
    return row


def unlock(conn, world_id):
    conn.execute("UPDATE worlds SET host=NULL, session=NULL, heartbeat=NULL, started=NULL WHERE id=?", (world_id,))


async def read_body(request: Request):
    blob = bytearray()
    async for chunk in request.stream():
        blob.extend(chunk)
        if len(blob) > MAX_BYTES:
            raise HTTPException(413, "Save too large")
    return bytes(blob)


def check_save(blob: bytes):
    # Section separators (@), record separators (|), and bare CR/LF can all
    # occur between top-level JSON objects in real game saves.
    if sum(record["host"] for _, record in player_records(blob)) != 1:
        raise HTTPException(422, "Expected exactly one hosting player record")


def write_version(world_id: str, version: int, blob: bytes):
    dest = version_path(world_id, version)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".upload-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class SessionRequest(BaseModel):
    session: str


class RollbackRequest(BaseModel):
    version: int
    current: int


class JoinRequest(BaseModel):
    code: str
    name: str
    steam_id: str | None = None
    device: str = ""


class InviteRequest(BaseModel):
    player: str | None = None
    hours: int = 24


# Administrator operations, shared by the HTTP API and planet-admin.
# Each runs inside the caller's transaction and reports problems as HTTPException.

def recover_world(conn, world_id, force=False):
    row = find(conn, world_id)
    if row["host"] and not describe(row)["stale"] and not force:
        raise HTTPException(409, "Host heartbeat is still live; recovery denied")
    unlock(conn, world_id)


def remove_world(conn, world_id):
    """Hide a world and free its name. Returns where its versions are kept."""
    row = find(conn, world_id)
    if row["host"]:
        raise HTTPException(409, f"World is locked by {row['host']}; removal denied")
    # World names cannot contain a newline, so this key never blocks a new world.
    conn.execute("UPDATE worlds SET removed=?, name_key=? WHERE id=?", (time.time(), f"removed\n{world_id}", world_id))
    return str(versions_dir(world_id).relative_to(data_dir()))


def rollback_world(conn, world_id, version, current):
    """Publish an old version again as the newest one. No version is changed or deleted."""
    row = find(conn, world_id)
    if row["host"]:
        raise HTTPException(409, f"World is locked by {row['host']}; rollback denied")
    if current != row["version"]:
        raise HTTPException(409, f"World changed meanwhile: it is now at version {row['version']}")
    if not 1 <= version < row["version"]:
        raise HTTPException(400, "Not an older version of this world")
    try:
        blob = version_path(world_id, version).read_bytes()
    except FileNotFoundError:
        raise HTTPException(404, "That version is no longer on the server") from None
    check_save(blob)
    write_version(world_id, row["version"] + 1, blob)
    conn.execute("UPDATE worlds SET version=?, sha256=?, updated=? WHERE id=?",
                 (row["version"] + 1, hashlib.sha256(blob).hexdigest(), time.time(), world_id))
    return describe(find(conn, world_id))


def find_player(conn, name):
    row = conn.execute("SELECT * FROM players WHERE name_key=?", ((name or "").strip().casefold(),)).fetchone()
    if not row:
        raise HTTPException(404, f"No player named {name!r}")
    return row


def add_player(conn, name, steam_id=None):
    cleaned = clean_name(name or "")
    if not cleaned:
        raise HTTPException(400, f"Player name must be 1-{MAX_NAME} printable characters")
    if conn.execute("SELECT 1 FROM players WHERE name_key=?", (cleaned.casefold(),)).fetchone():
        raise HTTPException(409, f"The name {cleaned!r} is taken; choose another")
    conn.execute("INSERT INTO players (name, name_key, steam_id, created) VALUES (?,?,?,?)", (cleaned, cleaned.casefold(), steam_id, time.time()))
    return cleaned


def normalize_code(code):
    return re.sub(r"[\s-]", "", code or "").upper()


def create_invite(conn, player_name=None, hours=24):
    """Make a one-time code. With player_name, it adds a device for that player instead of a new player."""
    if not 1 <= hours <= 24 * 7:
        raise HTTPException(400, "Invites can last 1 to 168 hours")
    if player_name is not None:
        player_name = find_player(conn, player_name)["name"]
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(10))
    now = time.time()
    conn.execute("INSERT INTO invites (hash, player, created, expires) VALUES (?,?,?,?)", (secret_hash(code), player_name, now, now + hours * 3600))
    return {"code": f"{code[:5]}-{code[5:]}", "player": player_name, "expires": now + hours * 3600}


def redeem_invite(conn, code, name, steam_id=None, device=""):
    invite = conn.execute("SELECT * FROM invites WHERE hash=?", (secret_hash(normalize_code(code)),)).fetchone()
    if not invite or invite["used"] or invite["expires"] < time.time():
        raise HTTPException(403, "This invite is not valid: it may be mistyped, used or expired. Ask for a new one")
    if steam_id is not None and not re.fullmatch(STEAM_ID_PATTERN, steam_id):
        raise HTTPException(400, "Not a Steam ID")
    owner = conn.execute("SELECT name FROM players WHERE steam_id=?", (steam_id,)).fetchone() if steam_id else None
    if invite["player"]:
        row = find_player(conn, invite["player"])
        if steam_id and (owner and owner["name"] != row["name"] or row["steam_id"] not in (None, steam_id)):
            raise HTTPException(409, f"This invite is for {row['name']}, but you are signed in to a different Steam account")
        name = row["name"]
        conn.execute("UPDATE players SET revoked=NULL, steam_id=COALESCE(steam_id, ?) WHERE name=?", (steam_id, name))
    else:
        if owner:
            raise HTTPException(409, f"Your Steam account already belongs to player {owner['name']}. Ask for an invite for {owner['name']} instead")
        name = add_player(conn, name, steam_id)
    token = secrets.token_urlsafe(32)
    now = time.time()
    conn.execute("INSERT INTO tokens (hash, player, device, created) VALUES (?,?,?,?)", (secret_hash(token), name, clean_name(device or "") or "unknown", now))
    # Failures above roll back, so a mistyped name does not use up the invite.
    conn.execute("UPDATE invites SET used=?, used_by=? WHERE hash=?", (now, name, invite["hash"]))
    return {"token": token, "player": name}


def list_players(conn):
    return [dict(row) for row in conn.execute(
        "SELECT players.name, players.steam_id, players.created, players.revoked, COUNT(tokens.hash) AS devices, "
        "MAX(tokens.last_used) AS last_seen FROM players LEFT JOIN tokens ON tokens.player = players.name "
        "GROUP BY players.name ORDER BY players.created")]


def revoke_player(conn, name):
    """Delete all of a player's tokens. Their name and history stay; a new invite for them restores access."""
    row = find_player(conn, name)
    conn.execute("DELETE FROM tokens WHERE player=?", (row["name"],))
    conn.execute("UPDATE players SET revoked=? WHERE name=?", (time.time(), row["name"]))


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/worlds")
def list_worlds(authorization: str | None = Header(default=None)):
    player(authorization)
    with transaction() as conn:
        return [describe(row) for row in conn.execute("SELECT * FROM worlds WHERE removed IS NULL ORDER BY created, id")]


@app.post("/worlds", status_code=201)
async def create_world(request: Request, name: str, filename: str, authorization: str | None = Header(default=None)):
    """Create a world from an existing save. It appears fully formed at version 1, unlocked."""
    creator = player(authorization)
    cleaned = clean_name(name)
    if not cleaned:
        raise HTTPException(400, f"World name must be 1-{MAX_NAME} printable characters")
    if not re.fullmatch(FILENAME_PATTERN, filename):
        raise HTTPException(400, "Unsafe save filename")
    blob = await read_body(request)

    def commit():
        check_save(blob)
        world_id, now = uuid.uuid4().hex, time.time()
        with transaction() as conn:
            if conn.execute("SELECT 1 FROM worlds WHERE name_key=?", (cleaned.casefold(),)).fetchone():
                raise HTTPException(409, f"A world named {cleaned!r} already exists")
            write_version(world_id, 1, blob)
            conn.execute(
                "INSERT INTO worlds (id, name, name_key, filename, version, sha256, created, updated, created_by) VALUES (?,?,?,?,1,?,?,?,?)",
                (world_id, cleaned, cleaned.casefold(), filename, hashlib.sha256(blob).hexdigest(), now, now, creator),
            )
            return describe(find(conn, world_id))

    # Parsing a multi-megabyte save is slow; keep it off the event loop so
    # other players' heartbeats are still answered.
    return await run_in_threadpool(commit)


@app.post("/worlds/{world_id}/claim")
def claim(world_id: str, authorization: str | None = Header(default=None)):
    name = player(authorization)
    with transaction() as conn:
        row = find(conn, world_id)
        if row["host"]:
            raise HTTPException(409, {"message": "World already claimed; never auto-steal", "status": describe(row)})
        session, now = uuid.uuid4().hex, time.time()
        conn.execute("UPDATE worlds SET host=?, session=?, heartbeat=?, started=? WHERE id=?", (name, session, now, now, world_id))
        return {"session": session, "version": row["version"], "filename": row["filename"], "player": name}


@app.post("/worlds/{world_id}/heartbeat")
def heartbeat(world_id: str, body: SessionRequest, authorization: str | None = Header(default=None)):
    name = player(authorization)
    with transaction() as conn:
        owned(conn, world_id, name, body.session)
        conn.execute("UPDATE worlds SET heartbeat=? WHERE id=?", (time.time(), world_id))
    return {"ok": True}


@app.get("/worlds/{world_id}/save")
def download(world_id: str, authorization: str | None = Header(default=None)):
    player(authorization)
    with transaction() as conn:
        row = find(conn, world_id)
    path = version_path(world_id, row["version"])
    if not path.is_file():
        raise HTTPException(503, "Committed save missing")
    return FileResponse(path, filename=row["filename"], media_type="application/octet-stream", headers={"X-Save-Version": str(row["version"]), "X-Save-SHA256": row["sha256"]})


@app.post("/worlds/{world_id}/save")
async def upload(world_id: str, request: Request, authorization: str | None = Header(default=None), x_session: str = Header(), x_base_version: int = Header()):
    name = player(authorization)
    blob = await read_body(request)

    def commit():
        check_save(blob)
        digest = hashlib.sha256(blob).hexdigest()
        with transaction() as conn:
            row = owned(conn, world_id, name, x_session)
            if x_base_version != row["version"]:
                raise HTTPException(409, "Save version mismatch")
            version, now = row["version"] + 1, time.time()
            write_version(world_id, version, blob)
            conn.execute("UPDATE worlds SET version=?, sha256=?, updated=?, heartbeat=? WHERE id=?", (version, digest, now, now, world_id))
        return {"version": version, "sha256": digest}

    return await run_in_threadpool(commit)


@app.post("/worlds/{world_id}/release")
def release(world_id: str, body: SessionRequest, authorization: str | None = Header(default=None)):
    name = player(authorization)
    with transaction() as conn:
        owned(conn, world_id, name, body.session)
        unlock(conn, world_id)
    return {"ok": True}


@app.post("/worlds/{world_id}/recover")
def recover(world_id: str, authorization: str | None = Header(default=None)):
    admin(authorization)
    with transaction() as conn:
        recover_world(conn, world_id)
    return {"ok": True, "warning": "Verify previous host's game is stopped and recover any unsynced local save first"}


@app.delete("/worlds/{world_id}")
def remove(world_id: str, authorization: str | None = Header(default=None)):
    admin(authorization)
    with transaction() as conn:
        return {"ok": True, "versions": remove_world(conn, world_id)}


@app.get("/worlds/{world_id}/versions")
def list_versions(world_id: str, authorization: str | None = Header(default=None)):
    """Versions still on disk, newest first."""
    player(authorization)
    with transaction() as conn:
        current = find(conn, world_id)["version"]
    result = []
    for version in range(current, 0, -1):
        try:
            info = version_path(world_id, version).stat()
        except FileNotFoundError:
            continue
        result.append({"version": version, "saved": info.st_mtime, "size": info.st_size})
    return result


@app.post("/worlds/{world_id}/rollback")
def rollback(world_id: str, body: RollbackRequest, authorization: str | None = Header(default=None)):
    admin(authorization)
    with transaction() as conn:
        return rollback_world(conn, world_id, body.version, body.current)


@app.post("/join")
def join(body: JoinRequest):
    """Trade a one-time invite code for a player token. No other authentication."""
    with transaction() as conn:
        return redeem_invite(conn, body.code, body.name, body.steam_id, body.device)


@app.get("/join/{code}", response_class=PlainTextResponse)
def join_instructions(code: str):
    # Says nothing about whether the code is valid.
    return "This is a Planet Sync invite. Install the client, then run:\n\n  planet-sync join <this address>\n"


@app.post("/admin/invites")
def invite(body: InviteRequest, authorization: str | None = Header(default=None)):
    admin(authorization)
    with transaction() as conn:
        return create_invite(conn, body.player, body.hours)


@app.get("/admin/players")
def players(authorization: str | None = Header(default=None)):
    admin(authorization)
    with transaction() as conn:
        return list_players(conn)


@app.delete("/admin/players/{name}")
def revoke(name: str, authorization: str | None = Header(default=None)):
    admin(authorization)
    with transaction() as conn:
        revoke_player(conn, name)
    return {"ok": True}


@app.api_route("/status", methods=["GET"])
@app.api_route("/save", methods=["GET", "POST"])
@app.api_route("/claim", methods=["POST"])
@app.api_route("/heartbeat", methods=["POST"])
@app.api_route("/release", methods=["POST"])
@app.api_route("/admin/recover", methods=["POST"])
def outdated_client():
    """Pre-0.2 single-world endpoints: fail with an instruction rather than a bare 404."""
    raise HTTPException(426, "This server hosts multiple worlds. Update your client: uv tool install --force .")
