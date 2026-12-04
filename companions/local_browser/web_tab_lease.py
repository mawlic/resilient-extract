"""Durable ownership records for disposable tabs in the shared KZ Chromium.

The Node worker closes each tab normally. The Python parent closes its exact target
again after timeout/crash; a no-agent janitor retries any failed cleanup later.
Only IDs recorded by the worker into a private, parent-created lease are eligible.
"""
from __future__ import annotations

import os
import re
import secrets
import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener
import json

from hermes_constants import get_hermes_home

_CDP = "http://127.0.0.1:9224"
_PATTERN = re.compile(r"[0-9a-fA-F]{32}\Z")
_PREFIX = "web-tab-lease-"
_SUFFIX = ".txt"
_OPENER = build_opener(ProxyHandler({}))  # A localhost CDP call must not use a proxy.


def lease_directory() -> Path:
    root = Path(get_hermes_home()) / "state" / "web-browser-tab-leases"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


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
    with _OPENER.open(_CDP + "/json/list", timeout=4) as response:
        rows = json.load(response)
    return {row["id"] for row in rows if row.get("type") == "page" and _PATTERN.fullmatch(row.get("id", ""))}


def reap_lease(path: Path) -> bool:
    """Close the worker's own target IDs and remove the lease only when verified gone.

    False leaves the file in place for the next janitor tick. No other page is
    inspected or closed. All callers must supply a path from lease_directory().
    """
    root = lease_directory()
    if path.parent != root or not path.name.startswith(_PREFIX) or not path.name.endswith(_SUFFIX):
        return False
    try:
        owned = _recorded_ids(path)
        for target_id in owned:
            if target_id in _targets():
                with _OPENER.open(_CDP + "/json/close/" + target_id, timeout=4) as response:
                    response.read(100)
        for _ in range(4):
            if not (set(owned) & _targets()):
                path.unlink()
                return True
            time.sleep(0.2)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False
    return False


def sweep_stale(grace_seconds: int = 150) -> dict[str, int]:
    """Retry only leases older than the worker's bounded 85s subprocess lifetime."""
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
