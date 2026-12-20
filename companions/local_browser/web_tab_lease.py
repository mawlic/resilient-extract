"""Durable ownership records for disposable tabs in the shared KZ Chromium.

The Node worker closes each tab normally. The Python parent closes its exact target
again after timeout/crash; a no-agent janitor retries any failed cleanup later.
Only IDs recorded by the worker into a private, parent-created lease are eligible.
"""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.request import ProxyHandler, build_opener
import json

from hermes_constants import get_hermes_home

_DEFAULT_PORT = "9224"
_PORT_KEY = "HERMES_LOCAL_BROWSER_CDP_PORT"
_PATTERN = re.compile(r"[0-9a-fA-F]{32}\Z")
_PREFIX = "web-tab-lease-"
_SUFFIX = ".txt"
_OPENER = build_opener(ProxyHandler({}))  # A localhost CDP call must not use a proxy.


def cdp_port() -> str:
    from hermes_cli.config import get_env_value_prefer_dotenv
    port = get_env_value_prefer_dotenv(_PORT_KEY)
    if port is None:
        return _DEFAULT_PORT
    if not re.fullmatch(r"[1-9][0-9]{0,4}", port) or int(port) > 65535:
        raise ValueError(f"Invalid {_PORT_KEY}: expected a TCP port")
    return port


def cdp_http() -> str:
    return f"http://127.0.0.1:{cdp_port()}"


def scoped_lease_directory(name: str) -> Path:
    port = cdp_port()
    root = Path(get_hermes_home()) / "state" / name
    if port != _DEFAULT_PORT:
        root = root / f"cdp-{port}"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def lease_directory() -> Path:
    return scoped_lease_directory("web-browser-tab-leases")


def create_lease() -> Path:
    root = lease_directory()
    path = root / (_PREFIX + secrets.token_hex(16) + _SUFFIX)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    return path


def _recorded_ids(path: Path) -> list[str]:
    if path.is_symlink() or path.stat().st_size > 512:
        raise ValueError("unsafe web tab lease")
    lines = path.read_text(encoding="ascii").splitlines()
    if len(lines) > 8 or any(not _PATTERN.fullmatch(line) for line in lines):
        raise ValueError("invalid web tab lease")
    return list(dict.fromkeys(lines))


def _targets() -> set[str]:
    with _OPENER.open(cdp_http() + "/json/list", timeout=4) as response:
        rows = json.load(response)
    return {row["id"] for row in rows if row.get("type") == "page" and _PATTERN.fullmatch(row.get("id", ""))}


def transferred_target() -> str | None:
    # Handoff storage is profile-local. Do not select multiple ports within
    # the same profile when a handoff is pending; drain before changing port.
    db = Path(get_hermes_home()) / 'state/web-search-handoff/queue.sqlite3'
    if not db.is_file():
        return None
    try:
        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=1)) as c:
            row = c.execute('SELECT tab FROM active WHERE slot=1').fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) == 'no such table: active':
            return None  # a concurrent first-time initializer has no transferred tab yet
        raise
    return row[0] if row and _PATTERN.fullmatch(row[0]) else None


def close_owned_target(target_id: str) -> bool:
    if not isinstance(target_id, str) or not _PATTERN.fullmatch(target_id):
        return False
    try:
        if target_id not in _targets():
            return True
        with _OPENER.open(cdp_http() + '/json/close/' + target_id, timeout=4) as response:
            response.read(100)
        for _ in range(4):
            if target_id not in _targets():
                return True
            time.sleep(0.2)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return False


def reap_lease(path: Path) -> bool:
    """Close the worker's own target IDs and remove the lease only when verified gone.

    False leaves the file in place for the next janitor tick. No other page is
    inspected or closed. All callers must supply a path from lease_directory().
    """
    root = lease_directory()
    if path.parent != root or not path.name.startswith(_PREFIX) or not path.name.endswith(_SUFFIX):
        return False
    try:
        held = transferred_target()
        owned = [target for target in _recorded_ids(path) if target != held]
        for target_id in owned:
            if target_id in _targets():
                with _OPENER.open(cdp_http() + "/json/close/" + target_id, timeout=4) as response:
                    response.read(100)
        for _ in range(4):
            if not (set(owned) & _targets()):
                path.unlink()
                return True
            time.sleep(0.2)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return False
    return False


def sweep_stale(grace_seconds: int = 300) -> dict[str, int]:
    """Wait beyond the longest 210 s Reddit worker and the parent's cleanup."""
    root = lease_directory()
    outcome = {"reaped": 0, "failed": 0, "pending": 0}
    now = time.time()
    for path in root.glob(_PREFIX + "*" + _SUFFIX):
        try:
            if path.is_symlink():
                outcome["failed"] += 1
            elif now - path.stat().st_mtime < grace_seconds:
                outcome["pending"] += 1
            elif reap_lease(path):
                outcome["reaped"] += 1
            else:
                outcome["failed"] += 1
        except OSError:
            outcome["failed"] += 1
    return outcome
