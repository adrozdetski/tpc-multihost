"""Single-world coordinator. SQLite transactions fence writers; no automatic lease stealing."""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

def data_dir():
    return Path(os.environ.get("DATA_DIR", "/data"))
MAX_BYTES = int(os.environ.get("MAX_SAVE_BYTES", "104857600"))
app = FastAPI(title="Planet Sync", version="0.1.0")


def db_path():
    data_dir().mkdir(parents=True, exist_ok=True)
    return data_dir() / "state.sqlite3"


@contextmanager
def transaction():
    conn = sqlite3.connect(db_path(), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS world (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL DEFAULT 0, filename TEXT, sha256 TEXT, host TEXT, session TEXT, heartbeat REAL, started REAL)")
        conn.execute("INSERT OR IGNORE INTO world (id) VALUES (1)")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def players():
    try:
        d = json.loads(os.environ.get("PLAYER_TOKENS_JSON", "{}"))
        if not isinstance(d, dict) or not d or not all(isinstance(x, str) and len(x) >= 24 for x in d.values()):
            raise ValueError("provide PLAYER_TOKENS_JSON with 24+ character tokens")
        if len(set(d.values())) != len(d):
            raise ValueError("duplicate tokens")
        return d
    except (ValueError, TypeError) as exc:
        raise RuntimeError(f"Invalid player configuration: {exc}") from exc


def player(authorization: str | None):
    token = (authorization or "").removeprefix("Bearer ")
    for name, expected in players().items():
        if hmac.compare_digest(token, expected):
            return name
    raise HTTPException(401, "Invalid player token")


def admin(authorization: str | None):
    expected = os.environ.get("ADMIN_TOKEN", "")
    token = (authorization or "").removeprefix("Bearer ")
    if len(expected) < 24 or not hmac.compare_digest(token, expected):
        raise HTTPException(401, "Invalid admin token")


def world(row):
    result = {k: row[k] for k in ("version", "filename", "sha256", "host", "heartbeat", "started")}
    result["stale"] = bool(row["host"] and (not row["heartbeat"] or time.time() - row["heartbeat"] > 120))
    return result


class SessionRequest(BaseModel):
    session: str


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/status")
def status(authorization: str | None = Header(default=None)):
    player(authorization)
    with transaction() as conn:
        return world(conn.execute("SELECT * FROM world WHERE id=1").fetchone())


@app.post("/claim")
def claim(authorization: str | None = Header(default=None)):
    name = player(authorization)
    with transaction() as conn:
        row = conn.execute("SELECT * FROM world WHERE id=1").fetchone()
        if row["host"]:
            raise HTTPException(409, {"message": "World already claimed; never auto-steal", "status": world(row)})
        session = uuid.uuid4().hex
        now = time.time()
        conn.execute("UPDATE world SET host=?, session=?, heartbeat=?, started=? WHERE id=1", (name, session, now, now))
        return {"session": session, "version": row["version"], "filename": row["filename"], "player": name}


def owned(conn, name, session):
    row = conn.execute("SELECT * FROM world WHERE id=1").fetchone()
    if row["host"] != name or not hmac.compare_digest(row["session"] or "", session):
        raise HTTPException(409, "Not current host/session")
    return row


@app.post("/heartbeat")
def heartbeat(body: SessionRequest, authorization: str | None = Header(default=None)):
    name = player(authorization)
    with transaction() as conn:
        owned(conn, name, body.session)
        conn.execute("UPDATE world SET heartbeat=? WHERE id=1", (time.time(),))
    return {"ok": True}


@app.get("/save")
def download(authorization: str | None = Header(default=None)):
    player(authorization)
    with transaction() as conn:
        row = conn.execute("SELECT * FROM world WHERE id=1").fetchone()
        if not row["version"]:
            raise HTTPException(404, "World not initialized")
        path = data_dir() / "versions" / f'{row["version"]:08d}.json'
        if not path.is_file():
            raise HTTPException(503, "Committed save missing")
        return FileResponse(path, filename=row["filename"], media_type="application/octet-stream", headers={"X-Save-Version": str(row["version"]), "X-Save-SHA256": row["sha256"]})


@app.post("/save")
async def upload(request: Request, authorization: str | None = Header(default=None), x_session: str = Header(), x_base_version: int = Header(), x_filename: str = Header()):
    name = player(authorization)
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}\.json", x_filename):
        raise HTTPException(400, "Unsafe save filename")
    blob = bytearray()
    async for chunk in request.stream():
        blob.extend(chunk)
        if len(blob) > MAX_BYTES:
            raise HTTPException(413, "Save too large")
    if len(blob) < 10 or b'"host"' not in blob and b'"host":' not in blob:
        raise HTTPException(422, "Unexpected save data (no host field)")
    # Save uses pipe-separated JSON objects rather than a single JSON document.
    # Parse every object-like segment and require a player entry to reduce accidental garbage commits.
    records = [parsed for part in blob.split(b"|") if isinstance((parsed := try_json(part)), dict) and type(parsed.get("host")) is bool]
    if not records or sum(rec["host"] for rec in records) != 1:
        raise HTTPException(422, "Expected exactly one hosting player record")
    digest = hashlib.sha256(blob).hexdigest()
    with transaction() as conn:
        row = owned(conn, name, x_session)
        if x_base_version != row["version"]:
            raise HTTPException(409, "Save version mismatch")
        if row["version"] and x_filename != row["filename"]:
            raise HTTPException(409, "World save filename changed")
        version = row["version"] + 1
        versions = data_dir() / "versions"
        versions.mkdir(parents=True, exist_ok=True)
        dest = versions / f"{version:08d}.json"
        fd, tmp = tempfile.mkstemp(dir=versions, prefix=".upload-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        conn.execute("UPDATE world SET version=?, filename=?, sha256=?, heartbeat=? WHERE id=1", (version, x_filename, digest, time.time()))
        return {"version": version, "sha256": digest}


def try_json(part):
    try:
        return json.loads(part.strip())
    except (ValueError, UnicodeDecodeError):
        return None


@app.post("/release")
def release(body: SessionRequest, authorization: str | None = Header(default=None)):
    name = player(authorization)
    with transaction() as conn:
        owned(conn, name, body.session)
        conn.execute("UPDATE world SET host=NULL, session=NULL, heartbeat=NULL, started=NULL WHERE id=1")
    return {"ok": True}


@app.post("/admin/recover")
def recover(authorization: str | None = Header(default=None)):
    admin(authorization)
    with transaction() as conn:
        row = conn.execute("SELECT * FROM world WHERE id=1").fetchone()
        if row["host"] and not world(row)["stale"]:
            raise HTTPException(409, "Host heartbeat is still live; recovery denied")
        conn.execute("UPDATE world SET host=NULL, session=NULL, heartbeat=NULL, started=NULL WHERE id=1")
    return {"ok": True, "warning": "Verify previous host's game is stopped and recover any unsynced local save first"}
