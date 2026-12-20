"""Bounded-lifetime tabs for human handoffs and automated reads in the profile’s Chromium.

Use this instead of raw Target.createTarget or /json/new: an exact target ID
is recorded immediately. Closing or expiry never touches any other tab,
profile, cookies or browser process. No URL path/query is stored in leases.
"""
from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import json
import os
import re
import socket
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from hermes_constants import get_hermes_home

def _lease_helper():
    candidate = Path(__file__).resolve().parents[1] / 'local_browser/web_tab_lease.py'
    if not candidate.is_file():
        candidate = Path(get_hermes_home()) / 'plugins/web/local_browser/web_tab_lease.py'
    spec = importlib.util.spec_from_file_location('managed_tab_lease_helper', candidate)
    if spec is None or spec.loader is None:
        raise RuntimeError('Local Browser lease helper unavailable')
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper


def cdp_http() -> str:
    return _lease_helper().cdp_http()

ID = re.compile(r'[A-Fa-f0-9]{32}\Z')
OPENER = build_opener(ProxyHandler({}))
RESEARCH = 'cron-research'
RESEARCH_TTL = 2100  # Longer than browser_exec's 1800-second hard maximum.


def root() -> Path:
    return _lease_helper().scoped_lease_directory('web-manual-tab-leases')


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
    with OPENER.open(cdp_http() + '/json/list', timeout=4) as response:
        return {r['id']: r for r in json.load(response) if r.get('type') == 'page' and ID.fullmatch(r.get('id', ''))}


def _browser_target_infos() -> list[dict]:
    # /json/list lacks openerId; use the browser endpoint, not URL or tab age.
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import connect
    with OPENER.open(cdp_http() + '/json/version', timeout=4) as response:
        endpoint = json.load(response).get('webSocketDebuggerUrl', '')
    authority = re.escape(urlsplit(cdp_http()).netloc)
    if not re.fullmatch(rf'ws://{authority}/devtools/browser/[A-Fa-f0-9-]+', endpoint):
        raise ValueError('Invalid browser CDP endpoint')
    try:
        with connect(endpoint, proxy=None, open_timeout=4, close_timeout=1) as ws:
            ws.send(json.dumps({'id': 1, 'method': 'Target.getTargets', 'params': {'filter': [{'type': 'page'}]}}))
            data = json.loads(ws.recv(timeout=4))
        if data.get('id') != 1 or not isinstance(data.get('result', {}).get('targetInfos'), list):
            raise ValueError('Invalid CDP target inventory')
        return data['result']['targetInfos']
    except WebSocketException as exc:
        raise OSError('Browser CDP inventory unavailable') from exc


def _research_popups(target_id: str) -> list[str]:
    pending = {row['targetId']: row for row in _browser_target_infos()
               if row.get('type') == 'page' and ID.fullmatch(row.get('targetId', ''))}
    profile = pending.get(target_id, {}).get('browserContextId')
    owned = {target_id}
    ordered = []
    while True:
        found = [tid for tid, row in pending.items() if tid not in owned and row.get('openerId') in owned
                 and (not profile or row.get('browserContextId') == profile) and not _lease_file(tid).exists()]
        if not found:
            return ordered[::-1]
        ordered.extend(found)
        owned.update(found)


def _lease_file(target_id: str) -> Path:
    if not ID.fullmatch(target_id):
        raise ValueError('Invalid target ID')
    return root() / (target_id + '.json')


def open_tab(url: str, ttl_seconds: int = 7200, purpose: str = 'human-action') -> str:
    if purpose == RESEARCH or not public_url(url) or not 60 <= ttl_seconds <= 86400 or not re.fullmatch(r'[a-z0-9-]{1,40}', purpose):
        raise ValueError('Invalid public URL, purpose or tab lifetime')
    return _create_tab(url, ttl_seconds, purpose, activate=True)


def _create_tab(url: str, ttl_seconds: int, purpose: str, *, activate: bool) -> str:
    # Chromium's /json/new endpoint requires PUT; it returns this exact new ID.
    req = Request(cdp_http() + '/json/new?' + quote(url, safe=''), method='PUT')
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
            with OPENER.open(cdp_http() + '/json/close/' + target_id, timeout=4) as response: response.read(100)
        finally:
            raise
    if activate:
        try:
            with OPENER.open(cdp_http() + '/json/activate/' + target_id, timeout=4) as response:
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
        # A human handoff owns just the explicitly recorded tab.
        popups = _research_popups(target_id) if record.get('purpose') == RESEARCH else []
        for tid in popups:
            if tid in targets():
                with OPENER.open(cdp_http() + '/json/close/' + tid, timeout=4) as response: response.read(100)
        gone = set(popups) | {target_id}
        if target_id in listed:
            current = urlsplit(listed[target_id].get('url', ''))
            # A person may have repurposed the tab: never close another site's page.
            if (record.get('purpose') != RESEARCH and current.geturl() != 'about:blank'
                    and current.scheme + '://' + current.netloc != record.get('origin')):
                return False
            with OPENER.open(cdp_http() + '/json/close/' + target_id, timeout=4) as response: response.read(100)
        for _ in range(4):
            if not (gone & targets().keys()):
                path.unlink()
                return True
            time.sleep(0.2)
    except (OSError, ValueError, KeyError, TypeError, ImportError, json.JSONDecodeError):
        pass
    return False  # Leave durable lease for retry/inspection.


def _human_holds() -> bool:
    from bots.desktop.lease import human_holds
    return human_holds()


@contextmanager
def research_tab():
    """Allocate a new leased tab for one bounded automated read, never reuse a user tab."""
    if _human_holds():
        raise RuntimeError('Bot Screen is held by a human')
    target_id = _create_tab('about:blank', RESEARCH_TTL, RESEARCH, activate=False)
    try:
        yield target_id
    except BaseException as exc:
        if _human_holds() or not close_tab(target_id):
            exc.add_note('Research tab cleanup deferred; lease retained')
        raise
    else:
        if _human_holds() or not close_tab(target_id):
            raise RuntimeError('Research tab cleanup deferred; lease retained')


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
                if _human_holds():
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
