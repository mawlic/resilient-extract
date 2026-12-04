import pytest

@pytest.fixture(autouse=True)
def configured_fixture_remote(monkeypatch):
    monkeypatch.setenv("HERMES_OZON_REMOTE_HOST", "fixture@fixture-host")
