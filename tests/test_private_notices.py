import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import hermes_constants
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from human_action import HumanActionOutbox
from provider import ResilientExtractProvider


def test_uses_calling_home_not_construction_home(tmp_path, monkeypatch):
    monkeypatch.setattr(hermes_constants, 'get_hermes_home', lambda: tmp_path)
    provider = ResilientExtractProvider()
    assert provider._notice_sink() is None
    state = tmp_path / 'state'
    state.mkdir()
    marker = state / 'web-private-notices.enabled'
    marker.touch(mode=0o600)
    assert provider._notice_sink()('https://www.ozon.ru/item?x', 'verification_required')
    assert (state / 'web-human-action-outbox.sqlite').is_file()
    marker.chmod(0o644)
    assert provider._notice_sink() is None
    marker.chmod(0o600)
    monkeypatch.setattr(hermes_constants, 'get_hermes_home', lambda: tmp_path / 'other')
    assert provider._notice_sink() is None


@pytest.mark.parametrize('action', ['login_required', 'auth_unavailable'])
def test_private_notice_records_failure_without_anonymous_rescue(tmp_path, monkeypatch, action):
    monkeypatch.setattr(hermes_constants, 'get_hermes_home', lambda: tmp_path)
    state = tmp_path / 'state'
    state.mkdir()
    (state / 'web-private-notices.enabled').touch(mode=0o600)
    outbox = HumanActionOutbox(state / 'web-human-action-outbox.sqlite', tmp_path / 'kanban.db')
    url = 'https://www.google.com/page'
    failure = {'url': url, 'content': '', 'error': 'auth_unverified'}
    if action != 'auth_unavailable':
        failure['human_action'] = action
    local = SimpleNamespace(name='local-browser', extract=AsyncMock(return_value=[failure]))
    public = SimpleNamespace(name='firecrawl', extract=AsyncMock(return_value=[]))
    paid = SimpleNamespace(name='brightdata-unlocker', extract=AsyncMock(return_value=[]))
    provider = ResilientExtractProvider(
        primary_provider=public, secondary_provider=local, secondary_backend=local.name,
        tertiary_provider=paid, tertiary_backend=paid.name, authenticated_extract_domains=['google.com'])

    row = asyncio.run(provider.extract([url]))[0]

    assert outbox.has_active_ticket(url, action)
    public.extract.assert_not_called()
    paid.extract.assert_not_called()
    assert row['error'] and row['content'] == '' and row['human_action'] == action
    assert row['attempted_backends'] == ['local-browser']
