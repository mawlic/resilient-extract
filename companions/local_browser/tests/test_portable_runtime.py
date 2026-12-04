import importlib.util
import os
from pathlib import Path
import sys

def test_node_runtime_is_explicitly_configurable(monkeypatch):
    monkeypatch.setenv("LOCAL_BROWSER_NODE", sys.executable)
    spec = importlib.util.spec_from_file_location("portable_browser_test", Path(__file__).parents[1] / "provider.py")
    provider = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(provider)
    assert provider._NODE == sys.executable
