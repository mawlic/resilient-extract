"""Bounded-lifetime tabs for human web handoffs in persistent KZ Chromium.

Use this instead of raw Target.createTarget or /json/new: an exact target ID
is recorded immediately. Closing or expiry never touches any other tab,
profile, cookies or browser process. No URL path/query is stored in leases.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import socket
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(os.environ.get("HERMES_REPO_ROOT", Path.home() / ".hermes" / "hermes-agent"))))
from hermes_constants import get_hermes_home

CDP = 'http://127.0.0.1:9224'
ID = re.compile(r'[A-Fa-f0-9]{32}\Z')
OPENER = build_opener(ProxyHandler({}))


def root() -> Path:
    p = Path(get_hermes_home()) / 'state' / 'web-manual-tab-leases'
    p.mkdir(mode=0o700, parents=True, exist_ok=True)
    return p


def public_url(value: str) -> bool:
    u = urlsplit(value)
    if u.scheme != 'https' or not u.hostname or u.username or u.password or u.query or u.fragment:
        return False
    try:
        addresses = {x[4][0] for x in socket.getaddrinfo(u.hostname, 443, type=socket.SOCK_STREAM)}
        return bool(addresses) and all(ipaddress.ip_address(address).is_global for address in addresses)
    except (OSError, ValueError):
        return False


def targets() -> dict[str, dict]:
    with OPENER.open(CDP + '/json/list', timeout=4) as response:
        return {r['id']: r for r in json.load(response) if r.get('type') == 'page' and ID.fullmatch(r.get('id', ''))}


def _lease_file(target_id: str) -> Path:
    if not ID.fullmatch(target_id):
        raise ValueError('Invalid target ID')
    return root() / (target_id + '.json')


def open_tab(url: str, ttl_seconds: int = 7200, purpose: str = 'human-action') -> str:
    if not public_url(url) or not 60 <= ttl_seconds <= 86400 or not re.fullmatch(r'[a-z0-9-]{1,40}', purpose):
        raise ValueError('Invalid public URL, purpose or tab lifetime')
    # Chromium's /json/new endpoint requires PUT; it returns this exact new ID.
    req = Request(CDP + '/json/new?' + quote(url, safe=''), method='PUT')
    with OPENER.open(req, timeout=6) as response:
        info = json.load(response)
    target_id = info.get('id', '')
    if not ID.fullmatch(target_id):
        raise RuntimeError('Browser did not identify the created tab')
    u = urlsplit(url)
    record = {'id': target_id, 'origin': f'{u.scheme}://{u.netloc}',
              'purpose': purpose, 'created_at': int(time.time()), 'expires_at': int(time.time()) + ttl_seconds}
    path = _lease_file(target_id)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(record, f, separators=(',', ':'))
            f.flush(); os.fsync(f.fileno())
    except Exception:
        # Fail closed: do not leave an untracked page if durable registration fails.
        try:
            with OPENER.open(CDP + '/json/close/' + target_id, timeout=4) as response: response.read(100)
        finally:
            raise
    try:
        with OPENER.open(CDP + '/json/activate/' + target_id, timeout=4) as response:
            response.read(100)
    except OSError:
        # The lease remains durable and the janitor can close the tab on expiry.
        raise RuntimeError('Created tab could not be activated; lease retained for cleanup')
    return target_id


def close_tab(target_id: str) -> bool:
    path = _lease_file(target_id)
    if path.is_symlink() or not path.is_file():
        return False  # Unowned/user tab.
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
        if record.get('id') != target_id or path.stat().st_size > 1024:
            return False
        listed = targets()
        if target_id in listed:
            current = urlsplit(listed[target_id].get('url', ''))
            # A person may have repurposed the tab: never close another site's page.
            if current.scheme + '://' + current.netloc != record.get('origin') and current.geturl() != 'about:blank':
                return False
            with OPENER.open(CDP + '/json/close/' + target_id, timeout=4) as response: response.read(100)
        for _ in range(4):
            if target_id not in targets():
                path.unlink()
                return True
            time.sleep(0.2)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        pass
    return False  # Leave durable lease for retry/inspection.


def sweep() -> dict[str, int]:
    result = {'closed': 0, 'pending': 0, 'failed': 0, 'human_active': 0}
    now = time.time()
    for path in root().glob('*.json'):
        try:
            if path.is_symlink() or path.stat().st_size > 1024:
                result['failed'] += 1; continue
            record = json.loads(path.read_text(encoding='utf-8'))
            target_id = record.get('id', '')
            if not ID.fullmatch(target_id) or path.name != target_id + '.json':
                result['failed'] += 1; continue
            if now < int(record['expires_at']):
                result['pending'] += 1; continue
            # Human handoff: avoid closing the tab during an active VNC takeover.
            try:
                from tools.bot_desktop.lease import human_holds
                if human_holds():
                    result['human_active'] += 1; continue
            except ImportError:
                result['failed'] += 1; continue
            if close_tab(target_id): result['closed'] += 1
            else: result['failed'] += 1
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            result['failed'] += 1
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Manage only explicitly owned temporary human-action tabs')
    sub = parser.add_subparsers(dest='command', required=True)
    new = sub.add_parser('open'); new.add_argument('url'); new.add_argument('--ttl-seconds', type=int, default=7200)
    new.add_argument('--purpose', default='human-action')
    end = sub.add_parser('close'); end.add_argument('target_id')
    sub.add_parser('sweep')
    args = parser.parse_args()
    try:
        if args.command == 'open':
            print(json.dumps({'target_id': open_tab(args.url, args.ttl_seconds, args.purpose), 'expires_in_seconds': args.ttl_seconds}))
        elif args.command == 'close':
            ok = close_tab(args.target_id); print(json.dumps({'closed': ok})); sys.exit(0 if ok else 2)
        else: print(json.dumps(sweep()))
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({'error': type(exc).__name__})); sys.exit(2)
