import json

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from client import cli
from server.app import app
from tests.conftest import ADMIN, P1, P2


def save(display, host, *guests):
    records = [f'{{"name":"{host}","host":true}}'] + [f'{{"name":"{g}","host":false}}' for g in guests]
    return ("|\r".join(records) + f'\r@\r{{"saveDisplayName":"{display}"}}\r@').encode()


class PC:
    """One player's machine: its own config and save folder, with the game faked."""

    def __init__(self, root, player, token, monkeypatch):
        self.player, self.token, self.monkeypatch = player, token, monkeypatch
        self.saves = root / player / "saves"
        self.saves.mkdir(parents=True)
        self.config = root / player / "config.json"
        self.configure()
        self.launches = 0
        self.session = lambda: None

    def configure(self, **extra):
        self.config.write_text(json.dumps({"url": "https://test", "player_name": self.player, "token": self.token, "save_dir": str(self.saves), **extra}))
        self.config.chmod(0o600)

    def run(self, *args, input=None):
        def launch(_c):
            self.launches += 1
            self.session()
        self.monkeypatch.setattr(cli, "CONFIG", self.config)
        self.monkeypatch.setattr(cli, "LOCAL_FILES", self.config.with_name("local-files.json"))
        self.monkeypatch.setattr(cli, "launch", launch)
        return CliRunner().invoke(cli.app, args, input=input)


@pytest.fixture
def pcs(api, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "api", lambda c, token=None: TestClient(app, headers={"Authorization": "Bearer " + (token or c["token"])}))
    monkeypatch.setattr(cli, "running", lambda: iter(()))
    monkeypatch.setattr(cli, "wait_game", lambda: None)
    return PC(tmp_path, "alice", P1, monkeypatch), PC(tmp_path, "bob", P2, monkeypatch)


def worlds(api):
    return api.get("/worlds", headers={"Authorization": f"Bearer {P1}"}).json()


def test_menu_adds_then_hosts_chosen_world(pcs, api):
    alice, _ = pcs
    (alice.saves / "Custom-1.json").write_bytes(save("Toxic", "alice"))
    (alice.saves / "notes.json").write_text("{}")
    r = alice.run(input="n\n1\n\ny\n1\n")
    assert r.exit_code == 0, r.output
    assert "notes.json" not in r.output
    assert alice.launches == 1
    [world] = worlds(api)
    assert (world["name"], world["version"], world["host"]) == ("Toxic", 2, None)


def test_play_picks_requested_world(pcs, api):
    alice, _ = pcs
    for n, name in ((1, "Mars"), (2, "Venus")):
        (alice.saves / f"Custom-{n}.json").write_bytes(save(name, "alice"))
        assert alice.run("add", f"Custom-{n}.json", "--name", name, input="y\n").exit_code == 0
    assert alice.run("play", "venus").exit_code == 0
    assert [(w["name"], w["version"]) for w in worlds(api)] == [("Mars", 1), ("Venus", 2)]
    assert alice.run("play", input="1\n").exit_code == 0
    assert [(w["name"], w["version"]) for w in worlds(api)] == [("Mars", 2), ("Venus", 2)]


def test_unrelated_local_save_with_same_filename_is_untouched(pcs, api):
    alice, bob = pcs
    (alice.saves / "Custom-1.json").write_bytes(save("Shared", "alice", "bob"))
    alice.run("add", "Custom-1.json", "--name", "Shared", input="y\n")
    private = save("Bob private", "bob")
    (bob.saves / "Custom-1.json").write_bytes(private)
    for _ in range(2):  # the second run must reuse the same file
        r = bob.run("play")
        assert r.exit_code == 0, r.output
    assert (bob.saves / "Custom-1.json").read_bytes() == private
    assert b'"name":"bob","host":true' in (bob.saves / "Custom-2.json").read_bytes()
    assert not (bob.saves / "Custom-3.json").exists()
    assert worlds(api)[0]["version"] == 3
    # Bob can share his own Custom-1 too, but not the copy of the shared world.
    assert "already shared" in str(bob.run("add", "Custom-2.json").exception)
    assert bob.run("add", "Custom-1.json", "--name", "Private", input="y\n").exit_code == 0


def test_player_missing_from_world_releases_lock(pcs, api):
    alice, bob = pcs
    (alice.saves / "Custom-1.json").write_bytes(save("Solo", "alice"))
    alice.run("add", "Custom-1.json", "--name", "Solo", input="y\n")
    r = bob.run("play")
    assert "Expected exactly one player" in str(r.exception)
    assert bob.launches == 0 and list(bob.saves.iterdir()) == []
    assert worlds(api)[0]["host"] is None


def test_failure_after_launch_keeps_lock(pcs, api):
    alice, _ = pcs
    path = alice.saves / "Custom-1.json"
    path.write_bytes(save("Solo", "alice"))
    alice.run("add", "Custom-1.json", "--name", "Solo", input="y\n")
    alice.session = path.unlink
    assert "Save not found" in str(alice.run("play").exception)
    assert worlds(api)[0]["host"] == "alice"


def test_migrated_world_keeps_its_configured_file(pcs):
    alice, _ = pcs
    world = {"id": cli.LEGACY_ID, "name": "Old", "filename": "Custom-1.json"}
    (alice.saves / "Custom-1.json").write_bytes(b"x")
    alice.run("paths")  # point LOCAL_FILES at this PC
    assert cli.local_path({"world_file": "Custom-1.json"}, alice.saves, world, [world]).name == "Custom-1.json"
    assert cli.local_path({}, alice.saves, world, [world]).name == "Custom-2.json"


def test_unsafe_server_filename_refused(pcs):
    alice, _ = pcs
    alice.run("paths")
    world = {"id": "w", "name": "Evil", "filename": "../../evil.json"}
    with pytest.raises(RuntimeError, match="unsafe filename"):
        cli.local_path({}, alice.saves, world, [world])


def test_add_accepts_filename_the_server_would_refuse(pcs, api):
    alice, _ = pcs
    (alice.saves / "My World.json").write_bytes(save("Mine", "alice"))
    r = alice.run("add", "My World.json", "--name", "Mine", input="y\n")
    assert r.exit_code == 0, r.output
    assert worlds(api)[0]["filename"] == "My-World.json"
    alice.run("play")
    assert [p.name for p in alice.saves.glob("*.json")] == ["My World.json"]


@pytest.mark.skipif(cli.sys.platform == "win32", reason="POSIX permissions")
def test_config_permissions_tightened(pcs):
    alice, _ = pcs
    alice.config.chmod(0o644)
    alice.run("status")
    assert alice.config.stat().st_mode & 0o777 == 0o600


def test_remove_then_share_again(pcs, api):
    alice, _ = pcs
    blob = save("Solo", "alice")
    (alice.saves / "Custom-1.json").write_bytes(blob)
    add = ("add", "Custom-1.json", "--name", "Solo")
    alice.run(*add, input="y\n")
    assert "admin" in str(alice.run("remove", "Solo").exception)
    alice.configure(admin_token=ADMIN)
    assert alice.run("remove", "Solo", input="n\n").exit_code == 1
    assert len(worlds(api)) == 1
    r = alice.run("remove", "Solo", input="y\n")
    assert r.exit_code == 0, r.output
    assert worlds(api) == []
    assert (alice.saves / "Custom-1.json").read_bytes() == blob
    assert alice.run(*add, input="y\n").exit_code == 0
