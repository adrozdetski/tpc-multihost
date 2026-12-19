import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from client import cli
from server import admin as admin_cli
from server.app import app
from tests.conftest import ADMIN, P1
from tests.test_client import pcs, save, worlds  # noqa: F401  (pcs is a fixture)

STEAM_A, STEAM_B = "76561190000000001", "76561190000000002"


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def invite(api, **body):
    r = api.post("/admin/invites", headers=auth(ADMIN), json=body)
    assert r.status_code == 200, r.text
    return r.json()["code"]


def join(api, code, name="carol", steam_id=STEAM_A, device="pc"):
    return api.post("/join", json={"code": code, "name": name, "steam_id": steam_id, "device": device})


def test_join_creates_player(api):
    code = invite(api)
    assert len(code) == 11 and code[5] == "-"
    r = join(api, code.lower().replace("-", " "))
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    assert r.json()["player"] == "carol"
    assert api.get("/worlds", headers=auth(token)).status_code == 200
    assert join(api, code, "dave", STEAM_B).status_code == 403  # used


def test_bad_invites(api, monkeypatch):
    assert join(api, "AAAAA-AAAAA").status_code == 403
    code = invite(api)
    assert join(api, code, name="alice").status_code == 409  # taken (imported from .env)
    assert join(api, code, steam_id="123").status_code == 400
    assert join(api, code, name="ok").status_code == 200  # failures did not use it up
    assert join(api, invite(api), name="carol2", steam_id=STEAM_A).status_code == 409  # Steam account already joined
    expired = invite(api, hours=1)
    real = time.time
    monkeypatch.setattr("server.app.time.time", lambda: real() + 3601)
    assert join(api, expired, name="late", steam_id=None).status_code == 403
    for hours in (0, 169):
        assert api.post("/admin/invites", headers=auth(ADMIN), json={"hours": hours}).status_code == 400


def test_invites_need_admin(api):
    assert api.post("/admin/invites", headers=auth(P1), json={}).status_code == 401
    assert api.get("/admin/players", headers=auth(P1)).status_code == 401
    assert api.delete("/admin/players/alice", headers=auth(P1)).status_code == 401


def test_second_device_and_revoke(api):
    first = join(api, invite(api)).json()["token"]
    code = invite(api, player="CAROL")
    assert join(api, code, name="ignored", steam_id=STEAM_B).status_code == 409  # someone else's Steam account
    second = join(api, code, name="ignored", device="laptop").json()
    assert second["player"] == "carol"
    rows = {row["name"]: row for row in api.get("/admin/players", headers=auth(ADMIN)).json()}
    assert (rows["carol"]["devices"], rows["carol"]["steam_id"]) == (2, STEAM_A)
    assert rows["alice"]["steam_id"] is None and rows["alice"]["last_seen"] is None
    assert api.delete("/admin/players/carol", headers=auth(ADMIN)).status_code == 200
    for token in (first, second["token"]):
        assert api.get("/worlds", headers=auth(token)).status_code == 401
    back = join(api, invite(api, player="carol")).json()["token"]
    assert api.get("/worlds", headers=auth(back)).status_code == 200
    assert api.post("/admin/invites", headers=auth(ADMIN), json={"player": "nobody"}).status_code == 404


def test_join_page_reveals_nothing(api):
    a = api.get(f"/join/{invite(api)}")
    b = api.get("/join/AAAAA-AAAAA")
    assert a.status_code == b.status_code == 200 and a.text == b.text and "planet-sync join" in a.text


def test_tokens_are_hashed(api, server_env):
    token = join(api, invite(api)).json()["token"]
    raw = (server_env / "state.sqlite3").read_bytes()
    assert token.encode() not in raw and P1.encode() not in raw


def test_env_tokens_imported_once(server_env, monkeypatch):
    with TestClient(app) as api:
        assert api.get("/worlds", headers=auth(P1)).status_code == 200
        api.post("/admin/players/alice", headers=auth(ADMIN))
        assert api.delete("/admin/players/alice", headers=auth(ADMIN)).status_code == 200
    # Still in the environment after an upgrade: neither re-imported nor needed.
    with TestClient(app) as api:
        assert api.get("/worlds", headers=auth(P1)).status_code == 401
    monkeypatch.delenv("PLAYER_TOKENS_JSON")
    with TestClient(app) as api:
        assert api.get("/health").status_code == 200


def test_starts_without_any_players(server_env, monkeypatch, capsys):
    monkeypatch.delenv("PLAYER_TOKENS_JSON")
    with TestClient(app) as api:
        assert api.get("/worlds", headers=auth(P1)).status_code == 401
    assert "planet-admin invite" in capsys.readouterr().out


def test_upgrade_from_0_3(server_env):
    with sqlite3.connect(server_env / "state.sqlite3") as db:
        db.execute("CREATE TABLE worlds (id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE, "
                   "filename TEXT NOT NULL, version INTEGER NOT NULL, sha256 TEXT NOT NULL, created REAL NOT NULL, "
                   "updated REAL NOT NULL, host TEXT, session TEXT, heartbeat REAL, started REAL, removed REAL)")
        db.execute("INSERT INTO worlds VALUES ('w1','Mars','mars','Custom-1.json',4,'x',1,2,'alice','s',3,3,NULL)")
    with TestClient(app) as api:
        [world] = api.get("/worlds", headers=auth(P1)).json()
        assert (world["name"], world["version"], world["host"], world["created_by"]) == ("Mars", 4, "alice", None)
        r = api.post("/worlds", headers=auth(P1), params={"name": "Venus", "filename": "Custom-2.json"}, content=save("Venus", "alice"))
        assert r.json()["created_by"] == "alice"


def admin(*args, input="y\n"):
    return CliRunner().invoke(admin_cli.app, list(args), input=input)


def test_planet_admin(api, server_env, monkeypatch):
    monkeypatch.setenv("PUBLIC_URL", "https://tpc.example/")
    r = admin("invite")
    link = r.output.split("planet-sync join ")[1].split()[0]
    url, code = cli.parse_invite(link)
    assert url == "https://tpc.example"
    assert join(api, code).status_code == 200
    assert "carol" in admin("players").output and "1 device" in admin("players").output
    api.post("/worlds", headers=auth(P1), params={"name": "Mars", "filename": "Custom-1.json"}, content=save("Mars", "alice"))
    world = worlds(api)[0]
    session = api.post(f"/worlds/{world['id']}/claim", headers=auth(P1)).json()["session"]
    assert "added by alice" in admin("worlds").output
    assert "still live" in str(admin("recover", "MARS").exception.detail)
    assert admin("recover", "mars", "--force").exit_code == 0
    assert worlds(api)[0]["host"] is None
    api.post(f"/worlds/{world['id']}/claim", headers=auth(P1))
    assert admin("remove", "mars").exit_code == 1  # locked
    admin("recover", "mars", "--force")
    assert admin("rollback", "mars", "--to", "1").exit_code == 1  # no older version
    assert admin("remove", "mars", input="n\n").exit_code == 1 and worlds(api)
    assert admin("remove", "mars").exit_code == 0 and not worlds(api)
    assert admin("revoke", "carol", "--yes").exit_code == 0
    assert "revoked" in admin("players").output
    assert "No world" in str(admin("recover", "mars").exception.detail)
    del session


def test_planet_admin_confirms_outside_the_lock(api, monkeypatch):
    """While planet-admin waits for an answer, players are not blocked."""
    api.post("/worlds", headers=auth(P1), params={"name": "Mars", "filename": "Custom-1.json"}, content=save("Mars", "alice"))
    seen = []

    def answer(*_args, **_kwargs):
        seen.append(api.get("/worlds", headers=auth(P1)).status_code)
        return True
    monkeypatch.setattr(admin_cli.typer, "confirm", answer)
    for command in (["remove", "mars"],):
        assert admin(*command).exit_code == 0
    assert seen == [200]


def test_steam_id_survives_rename():
    blob = (f'{{"id":{STEAM_A},"name":"old name","host":false}}|'
            f'{{"id":{STEAM_B},"name":"newname","host":true}}\r@').encode()
    # The Steam name changed to one that another player had.
    patched = cli.rewrite_host(blob, "newname", STEAM_A)
    assert b'"name":"old name","host":true' in patched and b'"name":"newname","host":false' in patched
    assert cli.rewrite_host(blob, "old name") == patched  # no Steam ID: by name
    assert cli.rewrite_host(blob, "old name", "76561190000000009") == patched  # unknown ID: by name
    with pytest.raises(RuntimeError, match="Steam ID"):
        cli.rewrite_host(blob, "someone", "76561190000000009")


@pytest.fixture
def new_pc(api, tmp_path, monkeypatch):
    config = tmp_path / "planet-sync" / "config.json"
    monkeypatch.setattr(cli, "CONFIG", config)
    monkeypatch.setattr(cli, "httpx", type("httpx", (), {"Client": lambda **kw: TestClient(app), "HTTPError": Exception}))
    steam = tmp_path / "steam" / "config"
    steam.mkdir(parents=True)
    monkeypatch.setattr(cli, "steam_config_dirs", lambda: [steam, tmp_path / "missing"])
    return config, steam


def loginusers(steam, *accounts):
    blocks = "".join(f'\t"{sid}"\n\t{{\n\t\t"AccountName"\t\t"acct"\n\t\t"PersonaName"\t\t"{name}"\n\t\t"MostRecent"\t\t"{recent}"\n\t\t"timestamp"\t\t"{ts}"\n\t}}\n'
                     for sid, name, recent, ts in accounts)
    (steam / "loginusers.vdf").write_text(f'"users"\n{{\n{blocks}}}\n')


def test_join_sets_up_config(api, new_pc):
    config, steam = new_pc
    loginusers(steam, (STEAM_B, "older", 0, 5), (STEAM_A, "carol", 1, 1))
    link = f"https://tpc.example/join/{invite(api)}"
    r = CliRunner().invoke(cli.app, ["join", link], input="2\n\n")
    assert r.exit_code == 0, r.output
    assert "Joined as older" in r.output
    c = json.loads(config.read_text())
    assert (c["url"], c["player_name"], c["steam_id"]) == ("https://tpc.example", "older", STEAM_B)
    assert config.stat().st_mode & 0o777 == 0o600
    assert api.get("/worlds", headers=auth(c["token"])).status_code == 200
    # Joining again (e.g. after a reinstall) asks first and keeps other settings.
    config.write_text(json.dumps({**c, "save_dir": "/games"}))
    r = CliRunner().invoke(cli.app, ["join", f"https://tpc.example/join/{invite(api, player='older')}"], input="n\n")
    assert r.exit_code == 1 and json.loads(config.read_text())["token"] == c["token"]
    r = CliRunner().invoke(cli.app, ["join", f"https://tpc.example/join/{invite(api, player='older')}", "--name", "Older"], input="y\n2\n")
    assert r.exit_code == 0, r.output
    c2 = json.loads(config.read_text())
    assert c2["save_dir"] == "/games" and c2["token"] != c["token"] and c2["player_name"] == "Older"


def test_join_without_steam(api, new_pc):
    config, _ = new_pc
    r = CliRunner().invoke(cli.app, ["join", f"https://tpc.example/join/{invite(api)}"], input="Dana\n")
    assert r.exit_code == 0, r.output
    assert json.loads(config.read_text())["steam_id"] is None


@pytest.mark.parametrize("link", ["http://tpc.example/join/AAAAA-AAAAA", "https://tpc.example/AAAAA", "AAAAA-AAAAA"])
def test_join_rejects_bad_links(new_pc, link):
    r = CliRunner().invoke(cli.app, ["join", link])
    assert r.exit_code == 1 and not new_pc[0].exists()


def test_steam_accounts_from_real_layout(tmp_path, monkeypatch):
    loginusers(tmp_path, (STEAM_A, "first", 0, 10), (STEAM_B, "second", 0, 20))
    monkeypatch.setattr(cli, "steam_config_dirs", lambda: [tmp_path])
    assert cli.steam_accounts() == [(STEAM_B, "second"), (STEAM_A, "first")]


def test_remote_admin_commands(pcs, api):
    alice, _ = pcs
    alice.configure(admin_token=ADMIN)
    r = alice.run("invite", "--hours", "2")
    assert r.exit_code == 0, r.output
    url, code = cli.parse_invite(r.output.split("planet-sync join ")[1].split()[0])
    assert url == "https://test"
    assert join(api, code, name="Erin Smith").status_code == 200
    assert "Erin Smith" in alice.run("players").output
    assert alice.run("revoke", "Erin Smith", input="y\n").exit_code == 0
    assert "revoked" in alice.run("players").output
