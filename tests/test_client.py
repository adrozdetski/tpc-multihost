import json

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from client import cli
from server.app import app
from tests.conftest import ADMIN, P1, P2


def save(display, host, *guests, seed=None):
    seed = seed or sum(display.encode())
    records = [f'{{"name":"{host}","host":true}}'] + [f'{{"name":"{g}","host":false}}' for g in guests]
    return ("|\r".join(records) + f'\r@\r{{"saveDisplayName":"{display}","worldSeed":{seed}}}\r@').encode()


class PC:
    """One player's machine: its own config and save folder, with the game faked."""

    def __init__(self, root, player, token, monkeypatch):
        self.player, self.token, self.monkeypatch = player, token, monkeypatch
        self.saves = root / player / "saves"
        self.saves.mkdir(parents=True)
        self.config = root / player / "config.json"
        self.configure()
        self.launches = 0
        self.session = self.save_in_game

    def save_in_game(self, path=None):
        """Change the world the way a play session does, leaving the host flags alone."""
        path = path or max(self.saves.glob("Custom-*.json"), key=lambda p: p.stat().st_mtime_ns)
        path.write_bytes(path.read_bytes() + b'{"played":1}\r@')

    def configure(self, **extra):
        self.config.write_text(json.dumps({"url": "https://test", "player_name": self.player, "token": self.token, "save_dir": str(self.saves), **extra}))
        self.config.chmod(0o600)

    def run(self, *args, input=None):
        def launch(_c):
            self.launches += 1
            self.session()
        self.monkeypatch.setattr(cli, "CONFIG", self.config)
        self.monkeypatch.setattr(cli, "LOCAL_FILES", self.config.with_name("local-files.json"))
        self.monkeypatch.setattr(cli, "SESSIONS", self.config.with_name("sessions.json"))
        self.monkeypatch.setattr(cli, "launch", launch)
        return CliRunner().invoke(cli.app, args, input=input)


@pytest.fixture
def pcs(api, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "api", lambda c, token=None: TestClient(app, headers={"Authorization": "Bearer " + (token or c["token"])}))
    monkeypatch.setattr(cli, "running", lambda: iter(()))
    monkeypatch.setattr(cli, "wait_game", lambda: None)
    monkeypatch.setattr(cli, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(cli, "RETRY_DELAYS", (0, 0))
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
    alice.session = lambda: alice.save_in_game(alice.saves / "My World.json")
    assert alice.run("play").exit_code == 0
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


@pytest.fixture
def solo(pcs):
    """Alice, with one shared world stored in Custom-1.json."""
    alice, _ = pcs
    (alice.saves / "Custom-1.json").write_bytes(save("Solo", "alice"))
    assert alice.run("add", "Custom-1.json", "--name", "Solo", input="y\n").exit_code == 0
    return alice


def backups(pc, stem):
    return list((pc.saves / "planet-sync-backups").glob(f"{stem}-*.json"))


def test_autosave_cannot_be_shared(pcs):
    alice, _ = pcs
    (alice.saves / "Backup.json").write_bytes(save("Solo", "alice"))
    assert "autosave" in str(alice.run("add", "Backup.json").exception)
    r = alice.run("add")
    assert "No saves available" in str(r.exception) and "Backup.json" in r.output
    world = {"id": "w", "name": "Shared in 0.2.0", "filename": "Backup.json"}
    assert cli.local_path({}, alice.saves, world, [world]).name == "Backup-2.json"
    cli.remember_local_file("w", "Backup.json", b"")
    assert cli.local_path({}, alice.saves, world, [world]).name == "Backup-2.json"


def test_forgot_to_save(solo, api):
    solo.session = lambda: None
    r = solo.run("play")
    assert r.exit_code == 0 and "was not saved" in r.output
    assert (worlds(api)[0]["version"], worlds(api)[0]["host"]) == (1, None)


@pytest.mark.parametrize("saved_after_autosave", [True, False])
def test_newer_autosave_is_kept(solo, saved_after_autosave):
    autosave, path = solo.saves / "Backup.json", solo.saves / "Custom-1.json"

    def session():
        solo.save_in_game(path)
        autosave.write_bytes(save("Other", "alice"))
        now = path.stat().st_mtime
        cli.os.utime(autosave, (now + (-0.001 if saved_after_autosave else 5),) * 2)
    solo.session = session
    assert solo.run("play").exit_code == 0
    assert len(backups(solo, "Backup")) == (0 if saved_after_autosave else 1)


def test_autosave_from_an_earlier_session_is_ignored(solo):
    autosave = solo.saves / "Backup.json"
    autosave.write_bytes(save("Other", "alice"))
    cli.os.utime(autosave, (1, 1))
    solo.run("play")
    assert backups(solo, "Backup") == []


def test_truncated_save_is_not_published(solo, api):
    path = solo.saves / "Custom-1.json"
    solo.session = lambda: path.write_bytes(path.read_bytes() + b'{"played":')
    assert "incomplete" in str(solo.run("play").exception)
    assert (worlds(api)[0]["version"], worlds(api)[0]["host"]) == (1, "alice")


def test_waits_for_save_to_finish(tmp_path, monkeypatch):
    path = tmp_path / "Custom-1.json"
    writes = [b"{}\r@ {", b"{}\r@ {}", b"{}\r@ {}\r@"]
    path.write_bytes(b"{}")
    monkeypatch.setattr(cli.time, "sleep", lambda _s: writes and path.write_bytes(writes.pop(0)))
    assert cli.settled_save(path, check_complete=True) == b"{}\r@ {}\r@"


def test_asks_before_replacing_unsynced_progress(solo, api):
    path = solo.saves / "Custom-1.json"
    solo.run("play")
    assert solo.run("play").exit_code == 0  # in sync: no question
    solo.save_in_game(path)
    offline = path.read_bytes()
    launches = solo.launches
    r = solo.run("play", input="n\n")
    assert r.exit_code == 1 and "changed on this PC" in r.output
    assert path.read_bytes() == offline and solo.launches == launches
    assert (worlds(api)[0]["version"], worlds(api)[0]["host"]) == (3, None)
    assert solo.run("play", input="y\n").exit_code == 0
    assert offline in [p.read_bytes() for p in backups(solo, "Custom-1")]


def test_reads_local_files_from_0_2_0(solo, api):
    [world] = worlds(api)
    cli.LOCAL_FILES.write_text(json.dumps({world["id"]: "Custom-1.json"}))
    assert solo.run("play").exit_code == 0
    assert cli.known_files()[world["id"]]["sha256"] == worlds(api)[0]["sha256"]


def flaky(monkeypatch, suffix, failures, reaches_server):
    """Make the first requests to an endpoint fail, before or after the server handles them."""
    real, left = TestClient.request, [failures]

    def send(self, method, url, **kw):
        if str(url).endswith(suffix) and method == "POST" and left[0]:
            left[0] -= 1
            if reaches_server:
                real(self, method, url, **kw)
            raise cli.httpx.ReadTimeout("timed out")
        return real(self, method, url, **kw)
    monkeypatch.setattr(TestClient, "request", send)


@pytest.mark.parametrize("reaches_server", [True, False])
@pytest.mark.parametrize("suffix", ["/save", "/release"])
def test_retries_lost_requests(solo, api, monkeypatch, suffix, reaches_server):
    flaky(monkeypatch, suffix, 1, reaches_server)
    r = solo.run("play")
    assert r.exit_code == 0, r.output
    assert "retrying" in r.output
    assert (worlds(api)[0]["version"], worlds(api)[0]["host"]) == (2, None)


def test_gives_up_and_keeps_lock(solo, api, monkeypatch):
    flaky(monkeypatch, "/save", 99, False)
    r = solo.run("play")
    assert "after 3 attempts" in str(r.exception) and "lock retained" in r.output
    assert (worlds(api)[0]["version"], worlds(api)[0]["host"]) == (1, "alice")


def test_conflict_after_retry_is_not_mistaken_for_success(solo, api):
    class Client:
        calls = 0

        def request(self, method, url, **kw):
            self.calls += 1
            if self.calls == 1:
                raise cli.httpx.ConnectError("down")
            return api.request(method, url, **{**kw, "headers": {**kw.get("headers", {}), "Authorization": f"Bearer {P1}"}})
    with pytest.raises(RuntimeError, match="409"):
        cli.publish(Client(), worlds(api)[0]["id"], "stolen", 1, save("Solo", "alice"))


def test_autosave_copy_failure_does_not_block_publishing(solo, api, monkeypatch):
    def fail(*_args):
        raise PermissionError("locked")
    monkeypatch.setattr(cli, "offer_autosave", fail)
    r = solo.run("play")
    assert r.exit_code == 0 and "Could not use" in r.output
    assert worlds(api)[0]["version"] == 2


def crash():
    raise RuntimeError("crashed")


def interrupted(pc, monkeypatch, session=None):
    """Host, then lose the launcher while the game is running. Progress is saved by default."""
    if session:
        pc.session = session
    with monkeypatch.context() as m:
        m.setattr(cli, "wait_game", crash)
        r = pc.run("play")
    assert "planet-sync resume" in r.output


def unlock(api):
    api.post(f"/worlds/{worlds(api)[0]['id']}/recover", headers={"Authorization": f"Bearer {ADMIN}"})


@pytest.fixture
def stale(monkeypatch):
    monkeypatch.setattr("server.app.STALE_SECONDS", -1)


def state(api):
    [world] = worlds(api)
    return world["version"], world["host"]


def download(api):
    return api.get(f"/worlds/{worlds(api)[0]['id']}/save", headers={"Authorization": f"Bearer {P1}"}).content


@pytest.mark.parametrize("command", ["resume", "play"])
def test_resume_publishes_and_releases(solo, api, monkeypatch, command):
    interrupted(solo, monkeypatch)
    assert state(api) == (1, "alice")
    assert "unfinished session" in solo.run("status").output
    launches = solo.launches
    r = solo.run(command)
    assert r.exit_code == 0, r.output
    assert state(api) == (2, None) and solo.launches == launches
    assert download(api) == (solo.saves / "Custom-1.json").read_bytes()
    assert "No unfinished session" in solo.run("resume").output
    assert solo.run("play").exit_code == 0  # in sync again: no question


def test_resume_when_only_the_release_was_lost(solo, api, monkeypatch):
    with monkeypatch.context() as m:
        flaky(m, "/release", 99, False)
        assert solo.run("play").exit_code == 1
    assert state(api) == (2, "alice")
    assert solo.run("resume").exit_code == 0
    assert state(api) == (2, None)


def test_resume_after_admin_unlock(solo, api, monkeypatch, stale):
    interrupted(solo, monkeypatch)
    unlock(api)
    assert state(api) == (1, None)
    assert solo.run("resume").exit_code == 0
    assert state(api) == (2, None)


def test_resume_never_overwrites_newer_versions(pcs, api, monkeypatch, stale):
    alice, bob = pcs
    (alice.saves / "Custom-1.json").write_bytes(save("Shared", "alice", "bob"))
    alice.run("add", "Custom-1.json", "--name", "Shared", input="y\n")
    interrupted(alice, monkeypatch)
    progress = (alice.saves / "Custom-1.json").read_bytes()
    unlock(api)
    during = []
    bob.session = lambda: (bob.save_in_game(), during.append(state(api)))
    assert bob.run("play").exit_code == 0
    theirs = download(api)
    assert "moved on" in str(alice.run("resume").exception)
    assert state(api) == (2, None) and download(api) == theirs
    assert (alice.saves / "Custom-1.json").read_bytes() == progress
    assert progress in [p.read_bytes() for p in backups(alice, "Custom-1")]


def test_resume_waits_while_someone_else_hosts(pcs, api, monkeypatch, stale):
    alice, bob = pcs
    (alice.saves / "Custom-1.json").write_bytes(save("Shared", "alice", "bob"))
    alice.run("add", "Custom-1.json", "--name", "Shared", input="y\n")
    interrupted(alice, monkeypatch)
    unlock(api)
    interrupted(bob, monkeypatch)
    assert "hosted by bob" in str(alice.run("resume").exception)
    assert state(api) == (1, "bob")
    assert cli.unfinished_sessions()


def test_resume_discard(solo, api, monkeypatch):
    interrupted(solo, monkeypatch)
    progress = (solo.saves / "Custom-1.json").read_bytes()
    assert solo.run("resume", "--discard", input="y\n").exit_code == 0
    assert state(api) == (1, None)
    assert progress in [p.read_bytes() for p in backups(solo, "Custom-1")]


def test_resume_before_install_never_publishes_the_old_file(solo, api):
    """A crash before the shared save was installed leaves an unrelated file in its place."""
    [world] = worlds(api)
    session = api.post(f"/worlds/{world['id']}/claim", headers={"Authorization": f"Bearer {P1}"}).json()["session"]
    solo.save_in_game()
    cli.record_session(world["id"], {"session": session, "base": 1, "file": "Custom-1.json", "installed": None, "process": [0, 0]})
    assert solo.run("resume").exit_code == 0
    assert state(api) == (1, None)


def test_resume_refuses_while_launcher_is_running(solo, api, monkeypatch):
    interrupted(solo, monkeypatch)
    [(world_id, pending)] = cli.unfinished_sessions().items()
    parent = cli.psutil.Process(cli.os.getppid())
    cli.record_session(world_id, {**pending, "process": [parent.pid, parent.create_time()]})
    assert "still running" in str(solo.run("resume").exception)
    assert state(api) == (1, "alice")


def test_resume_forgets_removed_world(solo, api, monkeypatch, stale):
    interrupted(solo, monkeypatch)
    unlock(api)
    api.delete(f"/worlds/{worlds(api)[0]['id']}", headers={"Authorization": f"Bearer {ADMIN}"})
    assert "no longer on the server" in solo.run("resume").output
    assert cli.unfinished_sessions() == {}


def autosaves(pc, blob, then=lambda: None, age=5):
    """A session in which the game autosaves blob, age seconds after the world's last save."""
    def session():
        then()
        path = pc.saves / "Backup.json"
        path.write_bytes(blob)
        now = (pc.saves / "Custom-1.json").stat().st_mtime + age
        cli.os.utime(path, (now, now))
    return session


@pytest.mark.parametrize("answer, version", [("y\n", 2), ("n\n", 1), ("", 1)])
def test_autosave_recovery_is_offered(solo, api, answer, version):
    blob = save("Solo", "alice") + b'{"auto":1}\r@'
    solo.session = autosaves(solo, blob)
    r = solo.run("play", input=answer)
    assert r.exit_code == 0 and "Publish the autosave" in r.output, r.output
    assert state(api) == (version, None)
    assert (download(api) == blob) == (version == 2)
    assert [p.read_bytes() for p in backups(solo, "Backup")] == [blob]


def test_autosave_rescues_truncated_save(solo, api, monkeypatch):
    path = solo.saves / "Custom-1.json"
    blob = save("Solo", "alice") + b'{"auto":1}\r@'
    # The cut-off save is the newer file here.
    interrupted(solo, monkeypatch, autosaves(solo, blob, lambda: path.write_bytes(b'{"cut')))
    later = path.stat().st_mtime + 10
    cli.os.utime(path, (later, later))
    r = solo.run("resume", input="n\n")
    assert "itself is unusable" in r.output and "incomplete" in str(r.exception)
    assert state(api) == (1, "alice")
    assert solo.run("resume", input="y\n").exit_code == 0
    assert download(api) == blob == path.read_bytes() and state(api) == (2, None)


@pytest.mark.parametrize("blob", [
    save("Solo", "alice", seed=999),  # same name, different world
    save("Solo", "bob", "alice"),  # autosaved by another host
    save("Solo", "alice")[:-1],  # incomplete
])
def test_doubtful_autosave_is_not_offered(solo, api, blob):
    solo.session = autosaves(solo, blob)
    r = solo.run("play", input="y\n")
    assert r.exit_code == 0 and "Publish the autosave" not in r.output
    assert state(api) == (1, None)
    assert [p.read_bytes() for p in backups(solo, "Backup")] == [blob]


def test_autosave_is_ambiguous_if_a_copy_of_the_world_was_played(solo, api):
    blob = save("Solo", "alice")
    copy = solo.saves / "Custom-9.json"
    solo.session = autosaves(solo, blob, lambda: copy.write_bytes(blob))
    assert "Publish the autosave" not in solo.run("play", input="y\n").output
    assert state(api) == (1, None)


def test_rollback(solo, api):
    original = download(api)
    solo.run("play")
    newest = download(api)
    assert "admin" in str(solo.run("rollback").exception)
    solo.configure(admin_token=ADMIN)
    assert "no older version" in str(solo.run("rollback", "--to", "2").exception)
    r = solo.run("rollback", input="1\ny\n")
    assert r.exit_code == 0, r.output
    assert state(api) == (3, None) and download(api) == original != newest
    assert solo.run("play").exit_code == 0
    assert state(api) == (4, None)
