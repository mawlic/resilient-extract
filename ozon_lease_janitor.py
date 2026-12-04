"""Retry durable Ozon CDP tab leases on KZ and historical rpi5.

Run with the Hermes runtime Python and PYTHONPATH pointing to the Hermes source.
Returns nonzero while any lease remains; never closes arbitrary browser targets.
"""
from __future__ import annotations

import os
from pathlib import Path
from provider import RegionalBrowserAdapter, AuthenticatedOzonAdapter


def sweep(*, lease_dir=None, runner=None, local=False, authenticated=False):
    if authenticated:
        return AuthenticatedOzonAdapter(lease_dir=lease_dir, runner=runner).sweep_leases()
    host = os.environ.get("HERMES_OZON_REMOTE_HOST", "")
    if not local and not host:
        root = Path(lease_dir or Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")) / "state/ozon-browser-leases")
        return {"failed": 1 if root.is_symlink() else len(list(root.glob("*.json")))}
    return RegionalBrowserAdapter(host=host, lease_dir=lease_dir,
                                  runner=runner, local=local).sweep_leases()


if __name__ == "__main__":
    # Each store is independent: a broken local sweep must not hide auth leases.
    failed = 0
    for name, options in (("local", {"local": True}),
                          ("auth", {"authenticated": True}),
                          ("remote", {})):
        try:
            failed += sweep(**options)["failed"]
        except Exception as exc:
            failed += 1  # Unknown pending count: never report a clean sweep.
            print(f"ozon {name} lease sweep failed: {type(exc).__name__}")
    print(f"ozon tab leases pending: {failed}")
    raise SystemExit(1 if failed else 0)
