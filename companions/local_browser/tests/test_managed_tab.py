import importlib.util
import io
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / 'scripts' / 'web_managed_tab.py'
if not ROOT.is_file():
    ROOT = Path(__file__).resolve().parents[4] / 'scripts' / 'web_managed_tab.py'
spec = importlib.util.spec_from_file_location('tested_web_managed_tab', ROOT)
assert spec is not None and spec.loader is not None
manual = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manual)


class Response(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *_): self.close()


class FakeCDP:
    def __init__(self, tid):
        self.id = tid
        self.pages = {}
        self.closed = []

    def open(self, request, timeout):
        url = request if isinstance(request, str) else request.full_url
        if '/json/new?' in url:
            self.pages[self.id] = {'id': self.id, 'url': 'https://example.com/verification', 'type': 'page'}
            return Response(json.dumps({'id': self.id}).encode())
        if '/json/activate/' in url:
            return Response(b'Activated')
        if url.endswith('/json/list'):
            return Response(json.dumps(list(self.pages.values())).encode())
        if '/json/close/' in url:
            self.closed.append(url.rsplit('/', 1)[1])
            self.pages.pop(self.id, None)
            return Response(b'Target is closing')
        raise AssertionError('Unexpected CDP request')


def test_managed_tab_has_bounded_lease_and_closes_only_own_target(monkeypatch, tmp_path):
    tid = 'A' * 32
    cdp = FakeCDP(tid)
    monkeypatch.setattr(manual, 'root', lambda: tmp_path)
    monkeypatch.setattr(manual, 'public_url', lambda u: u == 'https://example.com/verification')
    monkeypatch.setattr(manual, 'OPENER', cdp)
    assert manual.open_tab('https://example.com/verification', ttl_seconds=120) == tid
    record = json.loads((tmp_path / (tid + '.json')).read_text())
    assert record['origin'] == 'https://example.com'
    assert record['expires_at'] - record['created_at'] in (120, 121)
    assert 'verification' not in json.dumps(record)
    assert manual.close_tab(tid)
    assert cdp.closed == [tid]
    assert not (tmp_path / (tid + '.json')).exists()


def test_unowned_or_repurposed_target_is_never_closed(monkeypatch, tmp_path):
    tid = 'B' * 32
    cdp = FakeCDP(tid)
    monkeypatch.setattr(manual, 'root', lambda: tmp_path)
    monkeypatch.setattr(manual, 'OPENER', cdp)
    assert not manual.close_tab(tid)
    (tmp_path / (tid + '.json')).write_text(json.dumps({'id': tid, 'origin': 'https://example.com'}))
    cdp.pages[tid] = {'id': tid, 'url': 'https://another.example.org/', 'type': 'page'}
    assert not manual.close_tab(tid)
    assert cdp.closed == []
    assert (tmp_path / (tid + '.json')).exists()


def test_private_or_token_url_rejected_without_browser_side_effect(monkeypatch):
    assert not manual.public_url('http://127.0.0.1/')
    assert not manual.public_url('https://example.com/?token=private')
    assert not manual.public_url('https://example.com/#secret')
