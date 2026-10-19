from client.cli import is_game_process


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
