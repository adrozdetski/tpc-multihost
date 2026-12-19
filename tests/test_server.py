import hashlib
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from client.cli import rewrite_host
from server.app import app
from tests.conftest import ADMIN, P1, P2

SAMPLE = b'{"id":1,"name":"alice","host":true}|{"id":2,"name":"bob","host":false}|{"other":123}'


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def create(api, name="Mars", filename="Standard-1.json", content=SAMPLE):
    return api.post("/worlds", headers=auth(P1), params={"name": name, "filename": filename}, content=content)


def claim(api, world, token=P1):
    return api.post(f"/worlds/{world['id']}/claim", headers=auth(token))


def session_headers(token, session, base):
    return {**auth(token), "X-Session": session, "X-Base-Version": str(base)}


def test_host_switch():
    switched = rewrite_host(SAMPLE, "bob")
    assert b'"name":"alice","host":false' in switched
    assert b'"name":"bob","host":true' in switched
    assert b'{"other":123}' in switched
    with pytest.raises(RuntimeError):
        rewrite_host(SAMPLE, "unknown")


def test_lock_version_and_transfer(api):
    world = create(api).json()
    url = f"/worlds/{world['id']}"
    assert (world["version"], world["host"]) == (1, None)
    first = claim(api, world).json()
    assert claim(api, world, P2).status_code == 409
    headers = session_headers(P1, first["session"], 1)
    assert api.post(f"{url}/save", headers=headers, content=SAMPLE).json()["version"] == 2
    assert api.post(f"{url}/save", headers=headers, content=SAMPLE).status_code == 409
    d = api.get(f"{url}/save", headers=auth(P2))
    assert d.content == SAMPLE
    assert d.headers["x-save-sha256"] == hashlib.sha256(SAMPLE).hexdigest()
    body = {"session": first["session"]}
    assert api.post(f"{url}/release", headers=auth(P2), json=body).status_code == 409
    assert api.post(f"{url}/release", headers=auth(P1), json=body).status_code == 200
    second = claim(api, world, P2).json()
    upgraded = rewrite_host(d.content, "bob")
    assert api.post(f"{url}/save", headers=session_headers(P2, second["session"], 2), content=upgraded).json()["version"] == 3
    assert api.get("/worlds", headers=auth(P1)).json()[0]["host"] == "bob"


def test_worlds_are_independent(api):
    mars, venus = create(api, "Mars").json(), create(api, "Venus").json()
    a, b = claim(api, mars, P1).json(), claim(api, venus, P2).json()
    # A session for one world is worthless for another.
    crossed = session_headers(P1, a["session"], 1)
    assert api.post(f"/worlds/{venus['id']}/save", headers=crossed, content=SAMPLE).status_code == 409
    changed = SAMPLE.replace(b"123", b"456")
    assert api.post(f"/worlds/{venus['id']}/save", headers=session_headers(P2, b["session"], 1), content=changed).status_code == 200
    assert api.get(f"/worlds/{mars['id']}/save", headers=auth(P1)).content == SAMPLE
    assert [(w["name"], w["version"], w["host"]) for w in api.get("/worlds", headers=auth(P1)).json()] == [
        ("Mars", 1, "alice"), ("Venus", 2, "bob")]


def test_create_validation(api):
    assert create(api, filename="../bad.json").status_code == 400
    assert create(api, name="  ").status_code == 400
    assert create(api, name="evil\x1b[2J").status_code == 400
    assert create(api, content=b"hello world").status_code == 422
    two_hosts = b'{"name":"alice","host":true}\r@\r{"name":"bob","host":true}\r@'
    assert create(api, content=two_hosts).status_code == 422
    assert api.get("/worlds", headers=auth(P1)).json() == []
    assert create(api, name="Mars").status_code == 201
    assert create(api, name="mars").status_code == 409


def test_unknown_world(api):
    for path in ("nope", "..%2f..", "default"):
        assert api.get(f"/worlds/{path}/save", headers=auth(P1)).status_code == 404


def test_cr_at_delimiters_roundtrip(api):
    sample = (b'\xef\xbb\xbf\r{"world":1}\r@\r'
              b'{"name":"alice","id":42,"host":true}\r@\r'
              b'{"item":"iron"}|\r@')
    world = create(api, content=sample).json()
    assert api.get(f"/worlds/{world['id']}/save", headers=auth(P1)).content == sample


def test_auth(api):
    assert api.get("/worlds").status_code == 401
    assert api.get("/worlds", headers={"Authorization": b"Bearer \xe9\xe9"}).status_code == 401
    assert api.post("/worlds", params={"name": "x", "filename": "x.json"}, content=SAMPLE).status_code == 401
    assert api.get("/openapi.json").status_code == 404
    assert api.get("/docs").status_code == 404


def test_placeholder_tokens_refused(server_env, monkeypatch):
    monkeypatch.setenv("PLAYER_TOKENS_JSON", '{"alice":"replace-with-long-random-token-one"}')
    with pytest.raises(RuntimeError), TestClient(app):
        pass


def test_recover_only_when_stale(api, server_env):
    world = create(api).json()
    claim(api, world)
    url = f"/worlds/{world['id']}/recover"
    assert api.post(url, headers=auth(P1)).status_code == 401
    assert api.post(url, headers=auth(ADMIN)).status_code == 409
    with sqlite3.connect(server_env / "state.sqlite3") as db:
        db.execute("UPDATE worlds SET heartbeat=?", (time.time() - 300,))
    assert api.post(url, headers=auth(ADMIN)).status_code == 200
    assert claim(api, world, P2).status_code == 200


def legacy_database(data, version, blob):
    with sqlite3.connect(data / "state.sqlite3") as db:
        db.execute("CREATE TABLE world (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL DEFAULT 0, filename TEXT, sha256 TEXT, host TEXT, session TEXT, heartbeat REAL, started REAL)")
        db.execute("INSERT INTO world (id, version, filename, sha256) VALUES (1,?,?,?)",
                   (version, "Custom-1.json" if version else None, hashlib.sha256(blob).hexdigest()))
    if version:
        (data / "versions").mkdir()
        (data / "versions" / f"{version:08d}.json").write_bytes(blob)


@pytest.fixture
def upgraded(server_env):
    """Start the server on data that an older version left behind."""
    def start(version, blob):
        legacy_database(server_env, version, blob)
        return TestClient(app)
    return start


def test_migrates_single_world_server(upgraded, server_env):
    blob = SAMPLE + b'@{"saveDisplayName":"ToxicityTest"}'
    with upgraded(7, blob) as api:
        migrated_world_works(api, server_env, blob)


def migrated_world_works(api, server_env, blob):
    [world] = api.get("/worlds", headers=auth(P1)).json()
    assert (world["id"], world["name"], world["version"], world["filename"]) == ("default", "ToxicityTest", 7, "Custom-1.json")
    assert api.get("/worlds/default/save", headers=auth(P1)).content == blob
    session = claim(api, world).json()["session"]
    assert api.post("/worlds/default/save", headers=session_headers(P1, session, 7), content=SAMPLE).json()["version"] == 8
    assert (server_env / "versions" / "00000007.json").read_bytes() == blob
    assert len(api.get("/worlds", headers=auth(P1)).json()) == 1


def test_migrates_uninitialized_server(upgraded):
    with upgraded(0, b"") as api:
        assert api.get("/worlds", headers=auth(P1)).json() == []


def test_old_client_told_to_update(api):
    r = api.get("/status", headers=auth(P1))
    assert r.status_code == 426 and "Update your client" in r.text


def test_remove_is_admin_only_and_keeps_versions(api, server_env):
    world, other = create(api, "Mars").json(), create(api, "Venus").json()
    url = f"/worlds/{world['id']}"
    assert api.delete(url, headers=auth(P1)).status_code == 401
    session = claim(api, world).json()["session"]
    assert api.delete(url, headers=auth(ADMIN)).status_code == 409
    api.post(f"{url}/release", headers=auth(P1), json={"session": session})
    r = api.delete(url, headers=auth(ADMIN))
    assert r.status_code == 200
    assert (server_env / r.json()["versions"] / "00000001.json").read_bytes() == SAMPLE
    assert [w["id"] for w in api.get("/worlds", headers=auth(P1)).json()] == [other["id"]]
    assert claim(api, world).status_code == 404
    assert api.get(f"{url}/save", headers=auth(P1)).status_code == 404
    assert api.delete(url, headers=auth(ADMIN)).status_code == 404
    assert create(api, "Mars").status_code == 201  # the name is free again


def test_removed_migrated_world_stays_removed(upgraded, server_env):
    with upgraded(3, SAMPLE) as api:
        assert api.delete("/worlds/default", headers=auth(ADMIN)).status_code == 200
    with TestClient(app) as api:
        assert api.get("/worlds", headers=auth(P1)).json() == []
    assert (server_env / "versions" / "00000003.json").is_file()


def test_rollback_keeps_history(api, server_env):
    world = create(api).json()
    url = f"/worlds/{world['id']}"
    changed = SAMPLE.replace(b"123", b"456")
    session = claim(api, world).json()["session"]
    assert api.post(f"{url}/save", headers=session_headers(P1, session, 1), content=changed).status_code == 200

    def rollback(version, current, token=ADMIN):
        return api.post(f"{url}/rollback", headers=auth(token), json={"version": version, "current": current}).status_code

    assert rollback(1, 2) == 409  # locked
    api.post(f"{url}/release", headers=auth(P1), json={"session": session})
    assert rollback(1, 2, P1) == 401
    assert rollback(1, 1) == 409  # decided on outdated information
    assert [rollback(v, 2) for v in (2, 0, -1)] == [400, 400, 400]
    assert rollback(1, 2) == 200
    assert api.get(f"{url}/save", headers=auth(P1)).content == SAMPLE
    assert api.get("/worlds", headers=auth(P1)).json()[0]["sha256"] == hashlib.sha256(SAMPLE).hexdigest()
    assert [v["version"] for v in api.get(f"{url}/versions", headers=auth(P1)).json()] == [3, 2, 1]
    assert (server_env / "worlds" / world["id"] / "versions" / "00000002.json").read_bytes() == changed
    assert api.get(f"{url}/versions").status_code == 401
