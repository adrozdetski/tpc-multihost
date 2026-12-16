import shutil
import subprocess
import sys
import time

import pytest

from client.cli import is_game_process, running


def test_linux_truncated_name():
    assert is_game_process("Planet Crafter.")

def test_full_name():
    assert is_game_process("Planet Crafter.exe")

def test_executable_path():
    assert is_game_process("wine-preloader", "/games/Planet Crafter.exe")

def test_steam_is_not_game():
    assert not is_game_process("steam", "/usr/bin/steam", ["steam", "steam://rungameid/1284190"])

def test_other_proton_process():
    assert not is_game_process("wineserver", "wineserver", ["wineserver"])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX zombies")
def test_exited_child_is_not_running(tmp_path):
    game = tmp_path / "Planet Crafter.x86_64"
    shutil.copy(shutil.which("sleep"), game)
    child = subprocess.Popen([game, "30"])
    try:
        assert child.pid in [p.pid for p in running()]
        child.kill()
        deadline = time.monotonic() + 5
        while child.pid in [p.pid for p in running()] and time.monotonic() < deadline:
            time.sleep(0.05)  # deliberately not reaped: it is now a zombie
        assert child.pid not in [p.pid for p in running()]
    finally:
        child.kill()
        child.wait()
