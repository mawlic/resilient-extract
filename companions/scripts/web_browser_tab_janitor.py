"""Sweep only expired browser leases owned by the current Hermes profile."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from hermes_constants import get_hermes_home
from bots.desktop.lease import human_holds


def _load(name: str, path: Path):
    if not path.is_file():
        raise RuntimeError(f'{name} not installed in the active profile')
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'Cannot load {name}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    if human_holds():
        return 0
    home = Path(get_hermes_home())
    try:
        worker = _load('local_browser_lease_sweep', home / 'plugins/web/local_browser/web_tab_lease.py')
        manual = _load('web_managed_tab_sweep', home / 'scripts/web_managed_tab.py')
        worker.cdp_port()  # reject invalid configuration before any cleanup
        worker_result = worker.sweep_stale()
        manual_result = manual.sweep()
    except (OSError, ImportError, RuntimeError, ValueError) as exc:
        print(f'Web tab cleanup skipped: {type(exc).__name__}', file=sys.stderr)
        return 1
    worker_failed, manual_failed = worker_result['failed'], manual_result['failed']
    if worker_failed or manual_failed:
        print(f'Web tab leases left for retry: worker={worker_failed}, manual={manual_failed}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
