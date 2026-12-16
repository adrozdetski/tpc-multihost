import json

import pytest
from fastapi.testclient import TestClient

from server.app import app

P1 = "a" * 32
P2 = "b" * 32
ADMIN = "z" * 32


@pytest.fixture
def server_env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("DATA_DIR", str(data))
    monkeypatch.setenv("PLAYER_TOKENS_JSON", json.dumps({"alice": P1, "bob": P2}))
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN)
    return data


@pytest.fixture
def api(server_env):
    with TestClient(app) as c:
        yield c
