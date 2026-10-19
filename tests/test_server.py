import hashlib
import json
import pytest
from fastapi.testclient import TestClient
from server.app import app
from client.cli import rewrite_host

P1 = "a" * 32
P2 = "b" * 32
SAMPLE = b'{"id":1,"name":"alice","host":true}|{"id":2,"name":"bob","host":false}|{"other":123}'

@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PLAYER_TOKENS_JSON", json.dumps({"alice": P1, "bob": P2}))
    monkeypatch.setenv("ADMIN_TOKEN", "z" * 32)
    with TestClient(app) as c:
        yield c

def auth(token):
    return {"Authorization": f"Bearer {token}"}

def test_host_switch():
    switched = rewrite_host(SAMPLE, "bob")
    assert b'"name":"alice","host":false' in switched
    assert b'"name":"bob","host":true' in switched
    assert b'{"other":123}' in switched
    with pytest.raises(RuntimeError):
        rewrite_host(SAMPLE, "unknown")

def test_initial_upload_lock_version_and_transfer(api):
    a, b = auth(P1), auth(P2)
    assert api.get('/status').status_code == 401
    claim = api.post('/claim', headers=a).json()
    assert api.post('/claim', headers=b).status_code == 409
    headers = {**a, 'X-Session': claim['session'], 'X-Base-Version': '0', 'X-Filename': 'Standard-1.json'}
    r = api.post('/save', headers=headers, content=SAMPLE)
    assert r.status_code == 200, r.text
    assert r.json()['version'] == 1
    assert api.post('/save', headers=headers, content=SAMPLE).status_code == 409
    d = api.get('/save', headers=b)
    assert d.content == SAMPLE
    assert d.headers['x-save-sha256'] == hashlib.sha256(SAMPLE).hexdigest()
    assert api.post('/release', headers=b, json={'session': claim['session']}).status_code == 409
    assert api.post('/release', headers=a, json={'session': claim['session']}).status_code == 200
    second = api.post('/claim', headers=b).json()
    assert second['version'] == 1
    upgraded = rewrite_host(d.content, 'bob')
    hdr = {**b, 'X-Session': second['session'], 'X-Base-Version': '1', 'X-Filename': 'Standard-1.json'}
    assert api.post('/save', headers=hdr, content=upgraded).json()['version'] == 2
    assert api.get('/status', headers=a).json()['host'] == 'bob'

def test_validation(api):
    a = auth(P1)
    claim = api.post('/claim', headers=a).json()
    h = {**a, 'X-Session': claim['session'], 'X-Base-Version': '0', 'X-Filename': '../bad.json'}
    assert api.post('/save', headers=h, content=SAMPLE).status_code == 400
    h['X-Filename'] = 'Standard-1.json'
    assert api.post('/save', headers=h, content=b'hello world').status_code == 422


def test_initial_upload_with_cr_at_delimiters(api):
    # Real-world layout: sections separated by @ and bare carriage returns.
    sample = (b'\xef\xbb\xbf\r{"world":1}\r@\r'
              b'{"name":"alice","id":42,"host":true}\r@\r'
              b'{"item":"iron"}|\r@')
    claim = api.post('/claim', headers=auth(P1)).json()
    h = {**auth(P1), 'X-Session': claim['session'],
         'X-Base-Version': '0', 'X-Filename': 'Custom-1.json'}
    result = api.post('/save', headers=h, content=sample)
    assert result.status_code == 200, result.text
    assert api.get('/save', headers=auth(P1)).content == sample

def test_reject_two_host_records_cr_delimiters(api):
    sample = (b'{"name":"alice","host":true}\r@\r'
              b'{"name":"bob","host":true}\r@')
    claim = api.post('/claim', headers=auth(P1)).json()
    h = {**auth(P1), 'X-Session': claim['session'],
         'X-Base-Version': '0', 'X-Filename': 'Custom-1.json'}
    result = api.post('/save', headers=h, content=sample)
    assert result.status_code == 422
    assert api.get('/status', headers=auth(P1)).json()['version'] == 0
