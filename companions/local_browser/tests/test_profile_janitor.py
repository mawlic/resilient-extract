"""Exercise the runnable janitor against a disposable loopback browser fixture."""
import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


LOCAL = Path(__file__).resolve().parents[1]
SCRIPTS = LOCAL.parent / 'scripts'
if not SCRIPTS.is_dir():
    SCRIPTS = LOCAL.parents[2] / 'scripts'


def test_janitor_closes_only_its_profile_and_port(tmp_path):
    owned, unowned = 'A' * 32, 'B' * 32
    pages = {owned, unowned}
    closed = []

    class Browser(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == '/json/list':
                value = [{'id': target, 'type': 'page'} for target in sorted(pages)]
            elif self.path.startswith('/json/close/'):
                target = self.path.rsplit('/', 1)[1]
                closed.append(target)
                pages.discard(target)
                value = 'closing'
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

    profile = tmp_path / 'fixture-profile'
    local = profile / 'plugins/web/local_browser'
    scripts = profile / 'scripts'
    local.mkdir(parents=True)
    scripts.mkdir()
    shutil.copyfile(LOCAL / 'web_tab_lease.py', local / 'web_tab_lease.py')
    for name in ('web_managed_tab.py', 'web_browser_tab_janitor.py'):
        shutil.copyfile(SCRIPTS / name, scripts / name)
    with ThreadingHTTPServer(('127.0.0.1', 0), Browser) as server:
        port = str(server.server_port)
        worker = profile / 'state/web-browser-tab-leases' / f'cdp-{port}'
        other = profile / 'state/web-browser-tab-leases/cdp-9224-ignored'
        worker.mkdir(parents=True)
        other.mkdir()
        for directory, target in ((worker, owned), (other, unowned)):
            path = directory / 'web-tab-lease-fixture.txt'
            path.write_text(target + '\n')
            path.chmod(0o600)
            os.utime(path, (1, 1))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = dict(os.environ, HOME=str(tmp_path), HERMES_HOME=str(profile),
                       HERMES_LOCAL_BROWSER_CDP_PORT=port)
            result = subprocess.run([sys.executable, str(scripts / 'web_browser_tab_janitor.py')],
                                    env=env, cwd=tmp_path, text=True, capture_output=True, timeout=15)
            assert result.returncode == 0, result.stderr
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert closed == [owned]
    assert pages == {unowned}
    assert not list(worker.glob('*.txt'))
    assert len(list(other.glob('*.txt'))) == 1
