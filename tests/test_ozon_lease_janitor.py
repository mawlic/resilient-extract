"""The janitor must attempt all lease stores, even when one sweep fails."""
import runpy
import sys
import types
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ozon_lease_janitor.py"


@pytest.mark.parametrize("broken", ["local", "auth"])
def test_janitor_isolates_each_store_failure(monkeypatch, capsys, broken):
    calls = []

    class Regional:
        def __init__(self, *, local, **_kwargs):
            self.store = "local" if local else "remote"

        def sweep_leases(self):
            calls.append(self.store)
            if self.store == broken:
                raise OSError("store unavailable")
            return {"failed": 0}

    class Authenticated:
        def __init__(self, **_kwargs):
            pass

        def sweep_leases(self):
            calls.append("auth")
            if broken == "auth":
                raise OSError("store unavailable")
            return {"failed": 0}

    monkeypatch.setitem(sys.modules, "provider", types.SimpleNamespace(
        RegionalBrowserAdapter=Regional, AuthenticatedOzonAdapter=Authenticated,
        _browser_profile=lambda: types.SimpleNamespace(isolated_profile=lambda: False)))
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert exit_info.value.code == 1
    assert calls == ["local", "auth", "remote"]
    assert "ozon tab leases pending:" in capsys.readouterr().out
