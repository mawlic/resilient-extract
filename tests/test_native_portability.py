from pathlib import Path
from test_provider import ResilientExtractProvider, load_plugin_settings

def test_default_never_enables_billable_browser_fallback():
    assert ResilientExtractProvider()._max_browser_fallbacks_per_call == 0

def test_unconfigured_profile_keeps_billable_browser_disabled(monkeypatch):
    import hermes_cli.config
    monkeypatch.setattr(hermes_cli.config,'load_config',lambda: {})
    assert load_plugin_settings()['max_browser_fallbacks_per_call'] == 0

def test_runtime_helpers_have_no_operator_home_or_pinned_chrome():
    root=Path(__file__).resolve().parents[1]
    for name in ['provider.py','ozon_authenticated.js','ozon_remote.js','ozon_ephemeral.js']:
        source=(root/name).read_text()
        assert '/home/o/' not in source, name
        assert '/home/toa/' not in source, name
        assert '151.0.7922.34' not in source, name
