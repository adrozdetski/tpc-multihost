from client.cli import player_records, rewrite_host
import pytest


def test_section_markers_and_crlf_preserved():
    raw = (b'{"world":1}|\r\n@\r\n'
           b'{"id":1,"name":"adrozdetski","host":false}|\r\n'
           b'{"id":2,"name":"friend","host":true}|\r\n@\r\n'
           b'{"item":"rock"}|')
    assert [p['name'] for _, p in player_records(raw)] == ['adrozdetski','friend']
    result = rewrite_host(raw, 'adrozdetski')
    assert result.count(b'"host":true') == 1
    assert b'"name":"adrozdetski","host":true' in result
    assert b'"name":"friend","host":false' in result
    assert result.count(b'\r\n@\r\n') == 2
    assert result.replace(b'"host":true', b'"host":X').replace(b'"host":false', b'"host":X') == raw.replace(b'"host":true', b'"host":X').replace(b'"host":false', b'"host":X')


def test_bom_and_casefold():
    raw = b'\xef\xbb\xbf{"name":"ADROZDETSKI","host":true}|'
    assert rewrite_host(raw, 'adrozdetski') == raw


def test_mismatch_reports_names():
    with pytest.raises(RuntimeError, match='friend'):
        rewrite_host(b'{"name":"friend","host":true}|', 'adrozdetski')


def test_real_uploaded_save_carriage_return_sections():
    from pathlib import Path
    fixture = Path(__file__).parent / 'fixtures' / 'Custom-1.json'
    raw = fixture.read_bytes()
    assert raw.startswith(b'\xef\xbb\xbf\r')
    assert b'\r@\r' in raw
    assert [(p['name'], p['host']) for _, p in player_records(raw)] == [('adrozdetski', True)]
    assert rewrite_host(raw, 'adrozdetski') == raw
    assert b'\r@\r' in raw


def test_switch_host_with_cr_only_preserves_other_bytes():
    raw = (b'\xef\xbb\xbf\r{"x":"A@B|C", "nested": {"hello": "world"}}\r@\r'
           b'{"id":1,"name":"friend","host":true}\r'
           b'{"id":2,"name":"adrozdetski","host":false}\r@\r'
           b'{"tail":1}\r')
    assert [obj['name'] for _, obj in player_records(raw)] == ['friend', 'adrozdetski']
    patched = rewrite_host(raw, 'adrozdetski')
    assert b'"name":"friend","host":false' in patched
    assert b'"name":"adrozdetski","host":true' in patched
    assert patched.replace(b'"host":true', b'"host":X').replace(b'"host":false', b'"host":X') == raw.replace(b'"host":true', b'"host":X').replace(b'"host":false', b'"host":X')
