"""Exercise the actual worker environment, not test_provider's subprocess stub."""
from contextlib import contextmanager
import importlib.util
from pathlib import Path

import pytest
from agent import secret_scope
import hermes_constants

spec = importlib.util.spec_from_file_location('profile_browser', Path(__file__).parents[1] / 'provider.py')
assert spec is not None and spec.loader is not None
provider = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provider)


@contextmanager
def routed(home, values):
    home.mkdir(parents=True, exist_ok=True)
    if port := values.get('HERMES_LOCAL_BROWSER_CDP_PORT'):
        (home / 'config.yaml').write_text(f'browser:\n  cdp_url: http://127.0.0.1:{port}\n')
    token = hermes_constants.set_hermes_home_override(home)
    scope = secret_scope.set_secret_scope(values, profile_home=str(home))
    try:
        yield
    finally:
        secret_scope.reset_secret_scope(scope)
        hermes_constants.reset_hermes_home_override(token)


def test_worker_uses_only_active_profile_browser_settings(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    settings = {'HERMES_BROWSER_ACCOUNT_EMAIL': 'fixture@example.invalid',
                'HERMES_BROWSER_SEARCH_ENGINES': 'yandex',
                'HERMES_BROWSER_FAKE_IP_RANGES': '198.18.0.0/15',
                'HERMES_PLAYWRIGHT_MODULE': '/fixture/playwright'}
    for name in settings:
        monkeypatch.setenv(name, 'launch-only')
    monkeypatch.setenv('HERMES_OZON_CDP_URL', 'http://127.0.0.1:9226')
    for port, configured in [('9223', settings), ('9222', {})]:
        home = tmp_path / 'profiles' / port
        with routed(home, {'HERMES_LOCAL_BROWSER_CDP_PORT': port, **configured}):
            lease = provider._tab_lease.create_lease()
            env = provider._worker_env(lease)
            assert {k: env[k] for k in settings if k in env} == configured
            assert 'HERMES_OZON_CDP_URL' not in env
            assert env['HERMES_HOME'] == str(home)
            assert env['HERMES_LOCAL_BROWSER_CDP_PORT'] == port
            assert Path(env['HERMES_WEB_TAB_LEASE']) == lease
            assert lease.parent == home / 'state/web-browser-tab-leases' / f'cdp-{port}'


@pytest.mark.parametrize('port', [None, '', '0', '65536', '9224/path'])
def test_invalid_or_missing_profile_port_never_falls_back(tmp_path, monkeypatch, port):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_LOCAL_BROWSER_CDP_PORT', '9224')
    home = tmp_path / 'profiles' / 'other'
    with routed(home, {} if port is None else {'HERMES_LOCAL_BROWSER_CDP_PORT': port}):
        with pytest.raises(ValueError):
            provider._tab_lease.create_lease()
    assert not (home / 'state').exists()


def test_standalone_default_port_matches_explicit_interactive_endpoint(tmp_path, monkeypatch):
    from hermes_cli import config
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.delenv('HERMES_LOCAL_BROWSER_CDP_PORT', raising=False)
    endpoint = 'http://127.0.0.1:9224'
    monkeypatch.setattr(config, 'load_config', lambda: {'browser': {'cdp_url': endpoint}})
    assert provider._tab_lease.cdp_http() == endpoint
    assert provider._tab_lease.lease_directory() == tmp_path / 'state/web-browser-tab-leases'
    endpoint = 'http://127.0.0.1:9225'
    with pytest.raises(ValueError):
        provider._tab_lease.cdp_port()


def test_standalone_named_janitor_and_worker_do_not_borrow_launch_settings(tmp_path, monkeypatch):
    home = tmp_path / 'profiles' / 'standalone'
    home.mkdir(parents=True)
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_LOCAL_BROWSER_CDP_PORT', '9224')
    monkeypatch.setenv('HERMES_BROWSER_ACCOUNT_EMAIL', 'launch@example.invalid')
    with pytest.raises(ValueError):
        provider._tab_lease.sweep_stale()
    (home / '.env').write_text('HERMES_LOCAL_BROWSER_CDP_PORT=9225\n')
    from hermes_cli import config
    monkeypatch.setattr(config, 'load_config', lambda: {})
    with pytest.raises(ValueError):
        provider._tab_lease.cdp_port()
    monkeypatch.setattr(config, 'load_config', lambda: {'browser': {'cdp_url': 'http://127.0.0.1:9225'}})
    lease = provider._tab_lease.create_lease()
    env = provider._worker_env(lease)
    assert env['HERMES_LOCAL_BROWSER_CDP_PORT'] == '9225'
    assert 'HERMES_BROWSER_ACCOUNT_EMAIL' not in env


def test_foreign_scope_never_selects_another_homes_port(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    scope = secret_scope.set_secret_scope({'HERMES_LOCAL_BROWSER_CDP_PORT': '9223'},
                                          profile_home=str(tmp_path / 'profiles/other'))
    try:
        with pytest.raises(ValueError):
            provider._tab_lease.create_lease()
    finally:
        secret_scope.reset_secret_scope(scope)


def test_foreign_lease_cannot_be_passed_to_worker(tmp_path):
    with routed(tmp_path / 'one', {'HERMES_LOCAL_BROWSER_CDP_PORT': '9223'}):
        path = provider._tab_lease.create_lease()
    with routed(tmp_path / 'two', {'HERMES_LOCAL_BROWSER_CDP_PORT': '9222'}):
        with pytest.raises(ValueError):
            provider._worker_env(path)
        assert not provider._tab_lease.reap_lease(path)
    assert path.exists()


def test_reddit_continuation_never_crosses_home_or_browser(tmp_path):
    url = 'https://www.reddit.com/r/test/comments/abc123/'
    owner = tmp_path / 'one'
    with routed(owner, {'HERMES_LOCAL_BROWSER_CDP_PORT': '9223'}):
        token = provider._remember_reddit_continuation(url, {'queue': ['fixture']})
    for home, port in [(tmp_path / 'two', '9223'), (owner, '9222')]:
        with routed(home, {'HERMES_LOCAL_BROWSER_CDP_PORT': port}):
            assert provider._copy_reddit_continuation(token, url) is None
            row = provider.LocalBrowserProvider().extract([url], continuation_token=token)[0]
            assert row['error_code'] == 'invalid_continuation'
    with routed(owner, {'HERMES_LOCAL_BROWSER_CDP_PORT': '9223'}):
        assert provider._copy_reddit_continuation(token, url) == {'queue': ['fixture']}


@pytest.mark.parametrize('change', ['queue', 'launch_port', 'launch_home', 'in_flight', 'first_page', 'storage', 'stable'])
def test_reddit_cursor_bound_through_worker_and_storage(tmp_path, monkeypatch, change):
    import json
    import subprocess
    url = 'https://www.reddit.com/r/test/comments/abc123/'
    owner = tmp_path / 'profiles/owner'
    port = '9223'
    state = {'queue': ['first']}
    calls = []
    monkeypatch.setattr(provider, '_REDDIT_CONTINUATIONS', {})
    monkeypatch.setattr(provider._tab_lease, 'cdp_port', lambda: port)
    monkeypatch.setattr(provider._tab_lease, 'reap_lease', lambda _: True)
    worker_env = provider._worker_env

    @contextmanager
    def slot():
        nonlocal port
        if change == 'queue':
            port = '9222'
        yield

    def env(path):
        child = worker_env(path)
        if change == 'launch_port':
            child['HERMES_LOCAL_BROWSER_CDP_PORT'] = '9222'
        if change == 'launch_home':
            child['HERMES_HOME'] = str(tmp_path / 'profiles/other')
        return child

    def run(command, **kwargs):
        nonlocal port
        calls.append((kwargs['env']['HERMES_LOCAL_BROWSER_CDP_PORT'], json.loads(kwargs['input'] or 'null')))
        if change in ('in_flight', 'first_page'):
            port = '9222'
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            'authenticated': True, 'content': 'u/reader\nPrivate reply', 'partial': True,
            'reddit_source': 'authenticated-json', 'reddit_reply_count': 1, 'reddit_json_comment_nodes': 1,
            'reddit_continuation': {'queue': ['next']}}))

    public_url = provider._public_url

    def check_url(value):
        nonlocal port
        if change == 'storage' and calls:  # Response validation, before cursor rotation.
            port = '9222'
        return public_url(value)

    monkeypatch.setattr(provider, '_public_url', check_url)
    monkeypatch.setattr(provider, '_BROWSER_WORKER_SLOTS', slot())
    monkeypatch.setattr(provider, '_worker_env', env)
    monkeypatch.setattr(subprocess, 'run', run)
    with routed(owner, {'HERMES_LOCAL_BROWSER_CDP_PORT': port}):
        token = None if change == 'first_page' else provider._remember_reddit_continuation(url, state)
        before = dict(provider._REDDIT_CONTINUATIONS)
        row, = provider.LocalBrowserProvider().extract([url], continuation_token=token)
        if change == 'stable':
            assert calls == [('9223', state)]
            assert provider._copy_reddit_continuation(token, url) is None
            assert provider._copy_reddit_continuation(row['reddit_continuation_token'], url) == {'queue': ['next']}
        else:
            assert calls == ([('9223', state if token else None)] if change in ('in_flight', 'first_page', 'storage') else [])
            assert row.get('error_code') == 'invalid_continuation' and not row['content']
            assert 'reddit_continuation_token' not in row
            assert provider._REDDIT_CONTINUATIONS == before


def test_worker_never_inherits_a_launch_meter_or_ozon_seed(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    meter = tmp_path / '.hermes/reddit-archive/request-metrics/run-fixture.jsonl'
    meter.parent.mkdir(parents=True)
    meter.touch(mode=0o600)
    monkeypatch.setenv('HERMES_REDDIT_METER_FILE', str(meter))
    monkeypatch.setenv('HERMES_OZON_PUBLIC_SEED', '/launch-only/seed')
    with routed(tmp_path / 'other', {'HERMES_LOCAL_BROWSER_CDP_PORT': '9223'}):
        env = provider._worker_env(provider._tab_lease.create_lease())
        assert 'HERMES_REDDIT_METER_FILE' not in env
        assert 'HERMES_OZON_PUBLIC_SEED' not in env


def test_lease_directory_must_not_alias_a_different_home(tmp_path):
    other = tmp_path / 'other'
    other.mkdir()
    with routed(tmp_path / 'one', {'HERMES_LOCAL_BROWSER_CDP_PORT': '9223'}):
        (tmp_path / 'one/state').symlink_to(other, target_is_directory=True)
        with pytest.raises(ValueError):
            provider._tab_lease.create_lease()
    assert not list(other.iterdir())


def test_multiplex_9224_does_not_consume_unscoped_legacy_worker_leases(tmp_path):
    with routed(tmp_path / 'profiles' / 'owner', {'HERMES_LOCAL_BROWSER_CDP_PORT': '9224'}):
        root = provider._tab_lease.lease_directory()
        assert root.name == 'cdp-9224'


@pytest.mark.parametrize('bad', ['http://127.0.0.1:9224', 'http://example.org:9223'])
def test_refuse_interactive_browser_mismatch(tmp_path, monkeypatch, bad):
    from hermes_cli import config
    monkeypatch.setattr(config, 'load_config', lambda: {'browser': {'cdp_url': bad}})
    with routed(tmp_path / 'profiles' / 'reader', {'HERMES_LOCAL_BROWSER_CDP_PORT': '9223'}):
        with pytest.raises(ValueError):
            provider._tab_lease.cdp_http()


def test_reject_sibling_env_symlink(tmp_path):
    sibling = tmp_path / 'other'
    sibling.write_text('HERMES_LOCAL_BROWSER_CDP_PORT=9224\n')
    home = tmp_path / 'profiles' / 'reader'
    with routed(home, {}):
        (home / '.env').symlink_to(sibling)
        with pytest.raises(ValueError):
            provider._tab_lease.cdp_http()
