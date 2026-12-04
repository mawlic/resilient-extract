import importlib.util
import io
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('tested_web_tab_lease', ROOT / 'web_tab_lease.py')
assert spec is not None and spec.loader is not None
lease = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lease)


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class FakeCDP:
    def __init__(self, ids):
        self.ids = set(ids)
        self.closed = []

    def open(self, url, timeout):
        if url.endswith('/json/list'):
            return Response(json.dumps([{'id': x, 'type': 'page'} for x in self.ids]).encode())
        prefix = '/json/close/'
        if prefix in url:
            target_id = url.split(prefix, 1)[1]
            self.closed.append(target_id)
            self.ids.remove(target_id)
            return Response(b'Target is closing')
        raise AssertionError('Unexpected CDP URL')


def test_reap_exact_owned_target_never_other_pages(monkeypatch, tmp_path):
    owned, unowned = 'A' * 32, 'B' * 32
    f = tmp_path / 'web-tab-lease-test.txt'
    f.write_text(owned + '\n')
    cdp = FakeCDP([owned, unowned])
    monkeypatch.setattr(lease, 'lease_directory', lambda: tmp_path)
    monkeypatch.setattr(lease, '_OPENER', cdp)
    assert lease.reap_lease(f)
    assert cdp.closed == [owned]
    assert cdp.ids == {unowned}
    assert not f.exists()


def test_failed_cdp_retains_durable_lease_for_retry(monkeypatch, tmp_path):
    f = tmp_path / 'web-tab-lease-test.txt'
    f.write_text('A' * 32 + '\n')
    monkeypatch.setattr(lease, 'lease_directory', lambda: tmp_path)
    monkeypatch.setattr(lease, '_OPENER', type('Broken', (), {'open': lambda *_a, **_k: (_ for _ in ()).throw(OSError('down'))})())
    assert not lease.reap_lease(f)
    assert f.exists()


def test_sweep_waits_for_active_worker_then_removes_stale_lease(monkeypatch, tmp_path):
    f = tmp_path / 'web-tab-lease-test.txt'
    f.write_text('A' * 32 + '\n')
    monkeypatch.setattr(lease, 'lease_directory', lambda: tmp_path)
    monkeypatch.setattr(lease, '_OPENER', FakeCDP(['A' * 32]))
    monkeypatch.setattr(lease.time, 'time', lambda: 1000)
    os.utime(f, (920, 920))
    assert lease.sweep_stale() == {'reaped': 0, 'failed': 0, 'pending': 1}
    os.utime(f, (800, 800))
    assert lease.sweep_stale() == {'reaped': 1, 'failed': 0, 'pending': 0}
    assert not f.exists()
