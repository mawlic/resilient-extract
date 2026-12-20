from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if "agent.web_search_provider" not in sys.modules:
    try:
        import agent.web_search_provider
    except ModuleNotFoundError:
        agent = sys.modules.setdefault("agent", types.ModuleType("agent"))
        agent.__path__ = []
        provider_module = types.ModuleType("agent.web_search_provider")
        provider_module.WebSearchProvider = type("WebSearchProvider", (), {})
        sys.modules["agent.web_search_provider"] = provider_module
from provider import ResilientExtractProvider, load_plugin_settings

@pytest.fixture(autouse=True)
def isolate_lease_state(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("LOCAL_BROWSER_NODE", "/fixture/bin/node")


class StubBackend:
    def __init__(self, name, content="local content", error=""):
        self.name = name
        self.calls = []
        self.content = content
        self.error = error

    async def extract(self, urls, **_kwargs):
        self.calls.extend(urls)
        return [{"url": urls[0], "title": "Local", "content": self.content,
                 **({"error": self.error} if self.error else {})}]


class Regional:
    def __init__(self, error=""):
        self.calls = []
        self.error = error

    def extract_many(self, urls):
        self.calls.extend(urls)
        return {url: {"url": url, "title": "Ozon product", "content": "Product details",
                      **({"error": self.error, "content": ""} if self.error else {}),
                      "backend_used": "regional-browser",
                      "metadata": {"route": "regional-ozon-cdp", "sourceURL": url}}
                for url in urls}


def test_ozon_browser_first_without_touching_other_domains_or_backend():
    regional, primary = Regional(), StubBackend("firecrawl")
    ozon = "https://www.ozon.ru/product/sku-123/"
    other = "https://ozon.ru.evil.test/product/"
    provider = ResilientExtractProvider(primary_provider=primary,
        regional_browser_host="local", regional_browser_adapter=regional,
        max_browser_fallbacks_per_call=0)
    rows = asyncio.run(provider.extract([ozon, other]))
    assert regional.calls == [ozon]
    assert primary.calls == [other]
    assert rows[0]["attempted_backends"] == ["regional-browser"]
    assert rows[0]["metadata"]["route"] == "regional-ozon-cdp"


def test_large_batch_only_uses_bounded_regional_browser_attempts():
    regional, primary = Regional(), StubBackend("firecrawl")
    urls = [f"https://ozon.ru/product/{i}/" for i in range(8)]
    provider = ResilientExtractProvider(primary_provider=primary,
        regional_browser_host="local", regional_browser_adapter=regional,
        max_browser_fallbacks_per_call=0)
    rows = asyncio.run(provider.extract(urls))
    assert regional.calls == urls[:2]
    assert primary.calls == urls[2:]
    assert len(rows) == len(urls)


def test_regional_browser_failure_falls_through_local_firecrawl_brightdata():
    url = "https://ozon.ru/product/a/"
    regional = Regional(error="Regional browser captcha")
    local = StubBackend("local-browser", content="", error="captcha")
    firecrawl = StubBackend("firecrawl", content="", error="SCRAPE_ALL_ENGINES_FAILED")
    brightdata = StubBackend("brightdata-unlocker", content="Recovered product")
    provider = ResilientExtractProvider(primary_provider=local, primary_backend="local-browser",
        secondary_provider=firecrawl, secondary_backend="firecrawl",
        tertiary_provider=brightdata, tertiary_backend="brightdata-unlocker",
        regional_browser_host="local", regional_browser_adapter=regional,
        brightdata_balance_checker=lambda: True,
        max_browser_fallbacks_per_call=0)
    row = asyncio.run(provider.extract([url]))[0]
    assert regional.calls == local.calls == firecrawl.calls == brightdata.calls == [url]
    assert row["backend_used"] == "brightdata-unlocker"
    assert row["attempted_backends"] == ["regional-browser", "local-browser", "firecrawl", "brightdata-unlocker"]
    assert row["metadata"]["previous_error"]


@pytest.mark.parametrize("url", [
    "http://ozon.ru/", "https://ozon.ru.evil.test/", "https://evil.test/ozon.ru",
    "https://user@ozon.ru/", "https://user:pass@ozon.ru/",
    "https://ozon.ru:444/", "https://ozon.ru:bad/", "https://ozon.ru\\@evil.test/",
    "https://ozon.ru/%zz", "https://ozon.ru/\n", "https://ozon.ru/" + "a" * 2049,
    "https://Ｏｚｏｎ.ru/", "https://ozon.ru./", "https://ozon.ru/#bad\rheader",
])
def test_adapter_refuses_malformed_or_non_ozon_before_ssh(url):
    from provider import RegionalBrowserAdapter
    adapter = RegionalBrowserAdapter(host="fixture@fixture-host", runner=lambda *_args, **_kwargs: pytest.fail("SSH called"))
    assert adapter.extract_many([url])[url]["error"] == "Regional browser refused URL"


def test_adapter_uses_fixed_ssh_local_cdp_and_bounded_json_output():
    from provider import RegionalBrowserAdapter
    url = "https://www.ozon.ru/product/gmktec-123/?ref=test"
    calls = []

    def runner(command, **kwargs):
        calls.append((command, kwargs))
        if json.loads(kwargs["input"]).get("action") == "cleanup":
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            "url": url, "title": "GMKtec", "content": "mini PC", "status": 200,
        }).encode(), stderr=b"")

    result = RegionalBrowserAdapter(host="fixture@fixture-host", runner=runner).extract_many([url])[url]
    assert result["backend_used"] == "regional-browser"
    assert result["metadata"]["route"] == "regional-ozon-cdp"
    assert result["content"] == "mini PC"
    command, options = calls[0]
    assert command[:2] == ["ssh", "-T"] and command[-2] == "fixture@fixture-host"
    assert "ClearAllForwardings=yes" in command
    assert "StrictHostKeyChecking=yes" in command
    remote = shlex.split(command[-1])
    assert remote[:2] == ["/usr/bin/node", "-e"]
    assert "127.0.0.1:9226" in remote[-1]
    assert url not in command[-1]
    assert json.loads(options["input"])["url"] == url
    assert options["timeout"] <= 30 and options["capture_output"] is True


def test_kz_local_adapter_uses_kz_node_and_own_cdp_without_ssh(tmp_path):
    from provider import RegionalBrowserAdapter
    url = "https://www.ozon.ru/product/gmktec-123/?kz=1"
    calls = []

    def runner(command, **kwargs):
        calls.append((command, json.loads(kwargs["input"])))
        if calls[-1][1].get("action") == "cleanup":
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            "url": url, "title": "GMKtec", "content": "mini PC", "status": 200,
        }).encode(), stderr=b"")

    adapter = RegionalBrowserAdapter(host="fixture@fixture-host", local=True, runner=runner,
                                     lease_dir=tmp_path / "kz-leases")
    row = adapter.extract_many([url])[url]
    assert row["backend_used"] == "regional-browser"
    assert row["metadata"]["route"] == "kz-local-ozon-cdp"
    assert calls[0][0][:2] == ["/fixture/bin/node", "-e"]
    assert "ssh" not in calls[0][0]
    assert all(payload["mode"] == "kz-local" for _, payload in calls)
    assert url not in calls[0][0][-1]


def test_kz_ozon_redirect_survives_core_result_alignment(tmp_path):
    from provider import RegionalBrowserAdapter
    from tools.web_tools_extract import _align_extract_results

    requested = "https://www.ozon.ru/product/gmktec-m6-ultra-2732119014/"
    final = "https://www.ozon.ru/product/sku-2732119014/?__rr=1&sh=example"

    def runner(command, **kwargs):
        if json.loads(kwargs["input"]).get("action") == "cleanup":
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            "url": final, "title": "GMKtec M6 Ultra", "content": "GMKtec M6 Ultra 32 GB",
            "status": 200,
        }).encode(), stderr=b"")

    adapter = RegionalBrowserAdapter(host="fixture@fixture-host", local=True, runner=runner,
                                     lease_dir=tmp_path / "leases")
    row = adapter.extract_many([requested])[requested]
    aligned = _align_extract_results([requested], [row])[0]
    assert aligned["content"] == "GMKtec M6 Ultra 32 GB"
    assert aligned["metadata"]["finalURL"] == final


def test_owned_browser_subprocess_is_group_cleaned_after_success(monkeypatch):
    from provider import _run_owned_ozon
    killed = []
    class Process:
        pid = 43210
        returncode = 0
        def __init__(self, command, **kwargs):
            assert kwargs["start_new_session"] is True
            assert command[0].endswith("/node")
        def communicate(self, input=None, timeout=None):
            assert input == b'{"url":"https://www.ozon.ru/"}'
            return b'{"status":200}', b''
    monkeypatch.setattr("provider.subprocess.Popen", Process)
    monkeypatch.setattr("provider.os.killpg", lambda pid, sig: killed.append(pid))
    done = _run_owned_ozon(["/fixture/bin/node", "worker"],
                           input=b'{"url":"https://www.ozon.ru/"}', timeout=25)
    assert done.returncode == 0 and done.stdout == b'{"status":200}'
    assert killed == [43210]


def test_owned_browser_subprocess_kills_group_on_timeout(monkeypatch):
    from provider import _run_owned_ozon
    killed = []
    class Process:
        pid = 43211
        returncode = -9
        def __init__(self, command, **kwargs):
            assert kwargs["start_new_session"] is True
            self.calls = 0
        def communicate(self, input=None, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise subprocess.TimeoutExpired('node', timeout)
            return b'', b''
    monkeypatch.setattr("provider.subprocess.Popen", Process)
    monkeypatch.setattr("provider.os.killpg", lambda pid, sig: killed.append(pid))
    with pytest.raises(subprocess.TimeoutExpired):
        _run_owned_ozon(["node", "worker"], input=b'{}', timeout=25)
    assert killed == [43211]


def test_authenticated_ozon_adapter_uses_existing_browser_and_exact_lease(tmp_path):
    from provider import AuthenticatedOzonAdapter
    requested = "https://www.ozon.ru/product/gmktec-2732119014/"
    final = "https://www.ozon.ru/product/sku-2732119014/?__rr=1"
    target = "A" * 32
    calls = []
    def runner(command, **kwargs):
        data = json.loads(kwargs["input"])
        calls.append((command, data))
        if data.get("action") == "cleanup":
            assert data["targetId"] == target
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            "url": final, "title": "GMKtec M6", "content": "GMKtec M6 Ryzen 7640HS",
            "status": 200, "authenticated": True,
        }).encode(), stderr=("OZON_TARGET:" + target + "\n").encode())
    adapter = AuthenticatedOzonAdapter(runner=runner, lease_dir=tmp_path / "auth-leases")
    row = adapter.extract_many([requested])[requested]
    assert row["backend_used"] == "regional-browser"
    assert row["metadata"]["route"] == "kz-auth-ozon-cdp"
    assert row["metadata"]["authenticated"] is True
    assert row["metadata"]["sourceURL"] == requested
    assert calls[0][0][:2] == ["/fixture/bin/node", str(ROOT / "ozon_authenticated.js")]
    assert all("ssh" not in command for command, _ in calls)
    assert calls[0][1]["url"] == requested
    assert len(calls) == 2 and not list((tmp_path / "auth-leases").glob("*.json"))


def test_authenticated_ozon_adapter_refuses_unattested_or_missing_session(tmp_path):
    from provider import AuthenticatedOzonAdapter
    requested = "https://www.ozon.ru/product/sku-2732119014/"
    def runner(command, **kwargs):
        if json.loads(kwargs["input"]).get("action") == "cleanup":
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            "error": "login_required", "human_action": "login_required",
        }).encode(), stderr=b"")
    result = AuthenticatedOzonAdapter(runner=runner, lease_dir=tmp_path / "auth-leases")\
        .extract_many([requested])[requested]
    assert result["content"] == "" and result["human_action"] == "login_required"
    assert not list((tmp_path / "auth-leases").glob("*.json"))


def test_ephemeral_adapter_aligns_ozon_redirect_without_persistent_cdp_or_lease(tmp_path):
    from provider import EphemeralOzonAdapter
    from tools.web_tools_extract import _align_extract_results

    requested = "https://www.ozon.ru/product/gmktec-m6-ultra-2732119014/"
    final = "https://www.ozon.ru/product/sku-2732119014/?__rr=1"
    calls = []
    def runner(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            "url": final, "title": "GMKtec", "content": "GMKtec 32 GB", "status": 200,
        }).encode(), stderr=b"")

    adapter = EphemeralOzonAdapter(runner=runner, lease_dir=tmp_path / "leases")
    row = _align_extract_results([requested], [adapter.extract_many([requested])[requested]])[0]
    assert row["content"] == "GMKtec 32 GB"
    assert row["metadata"]["sourceURL"] == requested
    assert row["metadata"]["finalURL"] == final
    assert row["metadata"]["route"] == "kz-local-ozon-ephemeral"
    assert len(calls) == 1
    assert calls[0][0][:2] == ["/fixture/bin/node",
                               str(ROOT / "ozon_ephemeral.js")]
    assert json.loads(calls[0][1]["input"]) == {"url": requested}
    assert not list((tmp_path / "leases").glob("*.json"))


def test_ephemeral_adapter_rejects_redirect_to_different_product(tmp_path):
    from provider import EphemeralOzonAdapter

    requested = "https://www.ozon.ru/product/gmktec-m6-ultra-2732119014/"
    def runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            "url": "https://www.ozon.ru/product/sku-2732209330/", "title": "Other",
            "content": "Other product", "status": 200,
        }).encode(), stderr=b"")
    result = EphemeralOzonAdapter(runner=runner, lease_dir=tmp_path / "leases")\
        .extract_many([requested])[requested]
    assert result["error"]


def test_kz_ozon_redirect_to_different_product_is_not_attributed(tmp_path):
    from provider import RegionalBrowserAdapter

    requested = "https://www.ozon.ru/product/gmktec-m6-ultra-2732119014/"
    other = "https://www.ozon.ru/product/sku-2732209330/"

    def runner(command, **kwargs):
        if json.loads(kwargs["input"]).get("action") == "cleanup":
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            "url": other, "title": "Other product", "content": "Other product", "status": 200,
        }).encode(), stderr=b"")

    adapter = RegionalBrowserAdapter(host="fixture@fixture-host", local=True, runner=runner,
                                     lease_dir=tmp_path / "leases")
    assert adapter.extract_many([requested])[requested]["error"]


def test_default_ozon_route_avoids_persistent_cdp(monkeypatch):
    import provider as module
    used = []
    regional = Regional()
    def factory(**kwargs):
        used.append(kwargs)
        return regional
    monkeypatch.setattr(module, "EphemeralOzonAdapter", factory)
    monkeypatch.setattr(module, "RegionalBrowserAdapter", lambda **kwargs: pytest.fail("persistent CDP chosen"))
    url = "https://www.ozon.ru/product/gmktec-2732119014/"
    row = asyncio.run(ResilientExtractProvider(primary_provider=StubBackend("firecrawl"),
                                                 regional_browser_host="local").extract([url]))[0]
    assert row["backend_used"] == "regional-browser"
    assert used == [{}]


def test_default_ozon_route_selects_own_disposable_kz_browser(monkeypatch):
    import provider as module
    used = []
    regional = Regional()

    def factory(**kwargs):
        used.append(kwargs)
        return regional

    monkeypatch.setattr(module, "EphemeralOzonAdapter", factory)
    url = "https://www.ozon.ru/product/gmktec-123/"
    provider = ResilientExtractProvider(primary_provider=StubBackend("firecrawl"),
                                        regional_browser_host="local")
    row = asyncio.run(provider.extract([url]))[0]
    assert row["backend_used"] == "regional-browser"
    assert used == [{}]


@pytest.mark.parametrize("payload", [
    {"url": "https://evil.test/", "title": "X", "content": "text", "status": 200},
    {"url": "https://ozon.ru/", "title": "Доступ ограничен", "content": "Вы не робот", "status": 200},
    {"url": "https://ozon.ru/", "title": "Site can't be reached", "content": "ERR_CONNECTION_CLOSED", "status": 200},
    {"url": "https://ozon.ru/", "title": "X", "content": "text", "status": 403},
    {"url": "https://ozon.ru/", "title": "X", "content": "", "status": 200},
])
def test_adapter_rejects_unsafe_or_unusable_remote_response(payload):
    from provider import RegionalBrowserAdapter
    url = "https://ozon.ru/"
    def runner(command, **_kwargs):
        if json.loads(_kwargs["input"]).get("action") == "cleanup":
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload).encode(), stderr=b"")
    assert RegionalBrowserAdapter(host="fixture@fixture-host", runner=runner).extract_many([url])[url]["error"]


def test_adapter_rejects_oversized_or_timeout_response():
    from provider import RegionalBrowserAdapter
    url = "https://ozon.ru/"
    def huge(command, **_kwargs):
        if json.loads(_kwargs["input"]).get("action") == "cleanup":
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        return subprocess.CompletedProcess(command, 0, stdout=b"x" * 200000, stderr=b"")
    def timedout(command, **_kwargs):
        if json.loads(_kwargs["input"]).get("action") == "cleanup":
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        raise subprocess.TimeoutExpired(command, 24)
    for runner in (huge, timedout):
        assert RegionalBrowserAdapter(host="fixture@fixture-host", runner=runner).extract_many([url])[url]["error"]


@pytest.mark.parametrize("code", ["captcha_or_connection", "connection_failed"])
def test_remote_failure_code_is_classified_for_fallback(code):
    from provider import RegionalBrowserAdapter
    url = "https://ozon.ru/"
    def runner(command, **_kwargs):
        if json.loads(_kwargs["input"]).get("action") == "cleanup":
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        return subprocess.CompletedProcess(command, 1, stdout=json.dumps({"error": code}).encode(), stderr=b"")
    item = RegionalBrowserAdapter(host="fixture@fixture-host", runner=runner).extract_many([url])[url]
    assert code in item["error"]


def test_authenticated_domain_config_accepts_comma_separated_names(monkeypatch):
    config = sys.modules.setdefault("hermes_cli.config", types.ModuleType("hermes_cli.config"))
    monkeypatch.setattr(config, "load_config", lambda: {"web": {
        "authenticated_extract_domains": "ozon.ru,google.com,market.yandex.ru",
        "resilient_extract": {"regional_fetch_host": "fixture@fixture-host"}}}, raising=False)
    assert load_plugin_settings()["authenticated_extract_domains"] == [
        "ozon.ru", "google.com", "market.yandex.ru"]


def test_regional_browser_host_uses_existing_regional_fetch_host_setting(monkeypatch):
    config = sys.modules.setdefault("hermes_cli.config", types.ModuleType("hermes_cli.config"))
    monkeypatch.setattr(config, "load_config", lambda: {"web": {"resilient_extract": {
        "regional_fetch_host": "fixture@fixture-host", "regional_fetch_domains": "cbr.ru,www.cbr.ru",
    }}}, raising=False)
    assert load_plugin_settings()["regional_browser_host"] == "fixture@fixture-host"


def test_timeout_closes_only_reported_owned_target_and_keeps_failed_cleanup_for_retry(tmp_path):
    from provider import RegionalBrowserAdapter
    url = "https://ozon.ru/product/1/"
    owned, unrelated = "A" * 32, "B" * 32
    tabs = {owned, unrelated}
    attempts = []

    def runner(command, **kwargs):
        request = json.loads(kwargs["input"])
        if request.get("action") == "cleanup":
            attempts.append(request["lease"])
            assert request["targetId"] == owned
            if len(attempts) <= 2:
                raise OSError("CDP unavailable")
            tabs.remove(request["targetId"])
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        tabs.add(owned)
        raise subprocess.TimeoutExpired(command, 0.01,
                                        stderr=("OZON_TARGET:" + owned + "\n").encode())

    adapter = RegionalBrowserAdapter(host="fixture@fixture-host", runner=runner, lease_dir=tmp_path)
    assert "TimeoutExpired" in adapter.extract_many([url])[url]["error"]
    assert tabs == {owned, unrelated}
    assert len(attempts) == 2, "a bounded immediate follow-up must precede durable retry"
    assert list(tmp_path.glob("*.json")), "failed close must remain durable"
    assert adapter.sweep_leases()["failed"] == 0
    assert tabs == {unrelated}
    assert not list(tmp_path.glob("*.json"))


def test_transient_cleanup_failure_is_retried_immediately(tmp_path):
    from provider import RegionalBrowserAdapter
    url = "https://ozon.ru/product/1/"
    attempts = []
    def runner(command, **kwargs):
        request = json.loads(kwargs["input"])
        if request.get("action") == "cleanup":
            attempts.append(request["lease"])
            if len(attempts) == 1:
                raise OSError("CDP briefly unavailable")
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        raise subprocess.TimeoutExpired(command, 0.01, stderr=b'OZON_TARGET:' + b'A' * 32 + b'\n')
    adapter = RegionalBrowserAdapter(host="fixture@fixture-host", runner=runner, lease_dir=tmp_path)
    assert "TimeoutExpired" in adapter.extract_many([url])[url]["error"]
    assert len(attempts) == 2
    assert not list(tmp_path.glob("*.json"))


def test_concurrent_calls_are_serialized(tmp_path):
    import threading
    from provider import RegionalBrowserAdapter
    url = "https://ozon.ru/product/1/"
    active = 0
    peak = 0
    gate = threading.Barrier(2)
    def runner(command, **kwargs):
        nonlocal active, peak
        request = json.loads(kwargs["input"])
        if request.get("action") == "cleanup":
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        with guard:
            active += 1
            peak = max(peak, active)
        import time
        time.sleep(0.02)
        with guard:
            active -= 1
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            "url": url, "title": "Ozon", "content": "Product", "status": 200,
        }).encode(), stderr=b"")
    guard = threading.Lock()
    adapter = RegionalBrowserAdapter(host="fixture@fixture-host", runner=runner, lease_dir=tmp_path)
    def invoke():
        gate.wait()
        adapter.extract_many([url])
    threads = [threading.Thread(target=invoke) for _ in range(2)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=3)
    assert all(not t.is_alive() for t in threads)
    assert peak == 1


def test_unresolved_lease_blocks_new_navigation(tmp_path):
    from provider import RegionalBrowserAdapter
    token = "f" * 32
    (tmp_path / f"{token}.json").write_text(json.dumps({"lease": token, "targetId": "A" * 32}))
    requests = []
    def runner(command, **kwargs):
        request = json.loads(kwargs["input"])
        requests.append(request)
        raise OSError("cleanup unavailable")
    url = "https://ozon.ru/product/1/"
    item = RegionalBrowserAdapter(host="fixture@fixture-host", runner=runner, lease_dir=tmp_path).extract_many([url])[url]
    assert item["error"] == "Regional browser pending tab cleanup"
    assert requests == [{"action": "cleanup", "lease": token, "targetId": "A" * 32}]
    assert (tmp_path / f"{token}.json").exists()


def test_explicit_janitor_retries_durable_leases_without_starting_new_tab(tmp_path):
    from ozon_lease_janitor import sweep
    lease = "a" * 32
    (tmp_path / f"{lease}.json").write_text(json.dumps({"lease": lease, "targetId": "B" * 32}))
    requests = []
    def runner(command, **kwargs):
        request = json.loads(kwargs["input"])
        requests.append(request)
        return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
    assert sweep(lease_dir=tmp_path, runner=runner) == {"failed": 0}
    assert requests == [{"action": "cleanup", "lease": lease, "targetId": "B" * 32}]
    assert not (tmp_path / f"{lease}.json").exists()


def test_janitor_retries_kz_local_lease_with_kz_browser_only(tmp_path):
    from ozon_lease_janitor import sweep
    lease = "b" * 32
    (tmp_path / f"{lease}.json").write_text(json.dumps({"lease": lease, "contextId": "C" * 32}))
    calls = []

    def runner(command, **kwargs):
        calls.append((command, json.loads(kwargs["input"])))
        return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")

    assert sweep(lease_dir=tmp_path, runner=runner, local=True) == {"failed": 0}
    assert len(calls) == 1
    assert calls[0][0][:2] == ["/fixture/bin/node", "-e"]
    assert calls[0][1] == {"mode": "kz-local", "action": "cleanup", "lease": lease,
                           "contextId": "C" * 32}
    assert not (tmp_path / f"{lease}.json").exists()


def test_janitor_retries_authenticated_kz_exact_target_lease(tmp_path):
    from ozon_lease_janitor import sweep
    lease = "d" * 32
    (tmp_path / f"{lease}.json").write_text(json.dumps({"lease": lease, "targetId": "E" * 32}))
    calls = []
    def runner(command, **kwargs):
        calls.append((command, json.loads(kwargs["input"])))
        return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
    assert sweep(lease_dir=tmp_path, runner=runner, authenticated=True) == {"failed": 0}
    assert calls[0][0][:2] == ["/fixture/bin/node", str(ROOT / "ozon_authenticated.js")]
    assert calls[0][1] == {"action": "cleanup", "lease": lease, "targetId": "E" * 32}
    assert not (tmp_path / f"{lease}.json").exists()


def test_local_parent_persists_exact_context_id_on_timeout(tmp_path):
    from provider import RegionalBrowserAdapter
    lease_ids = []
    def runner(command, **kwargs):
        request = json.loads(kwargs["input"])
        if request.get("action") == "cleanup":
            lease_ids.append(request)
            if len(lease_ids) < 3:
                raise OSError("temporarily unavailable")
            return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true}', stderr=b"")
        raise subprocess.TimeoutExpired(command, 0.01, stderr=b'OZON_CONTEXT:' + b'A' * 32 + b'\n')
    adapter = RegionalBrowserAdapter(host="fixture@fixture-host", runner=runner, lease_dir=tmp_path, local=True)
    assert "TimeoutExpired" in adapter.extract_many(["https://ozon.ru/"])["https://ozon.ru/"]["error"]
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text())["contextId"] == "A" * 32
    assert all(row.get("contextId") == "A" * 32 and "targetId" not in row for row in lease_ids)
    assert adapter.sweep_leases() == {"failed": 0}
    assert not list(tmp_path.glob("*.json"))


def test_remote_adapter_uses_explicit_operator_host(monkeypatch):
    from provider import RegionalBrowserAdapter
    monkeypatch.setenv("HERMES_OZON_REMOTE_HOST", "fixture@fixture-host")
    adapter = RegionalBrowserAdapter(host="fixture@fixture-host")
    assert adapter._command()[-2] == "fixture@fixture-host"


def test_remote_adapter_rejects_missing_or_different_opt_in(monkeypatch):
    from provider import RegionalBrowserAdapter
    monkeypatch.delenv("HERMES_OZON_REMOTE_HOST", raising=False)
    with pytest.raises(ValueError):
        RegionalBrowserAdapter(host="fixture@fixture-host")
    monkeypatch.setenv("HERMES_OZON_REMOTE_HOST", "fixture@fixture-host")
    with pytest.raises(ValueError):
        RegionalBrowserAdapter(host="other@fixture-host")


def test_unconfigured_remote_janitor_keeps_unknown_pending_leases(monkeypatch, tmp_path):
    import ozon_lease_janitor
    monkeypatch.delenv("HERMES_OZON_REMOTE_HOST", raising=False)
    (tmp_path / "pending.json").write_text("{}")
    assert ozon_lease_janitor.sweep(lease_dir=tmp_path) == {"failed": 1}
    assert (tmp_path / "pending.json").exists()


def test_unconfigured_remote_janitor_is_optional_when_empty(monkeypatch, tmp_path):
    import ozon_lease_janitor
    monkeypatch.delenv("HERMES_OZON_REMOTE_HOST", raising=False)
    assert ozon_lease_janitor.sweep(lease_dir=tmp_path) == {"failed": 0}


@pytest.mark.parametrize("explicit,fetch,expected", [("local", "", "local"), ("", "fixture@fixture-host", "")])
def test_explicit_local_browser_route_is_loaded(monkeypatch, explicit, fetch, expected):
    config = sys.modules.setdefault("hermes_cli.config", types.ModuleType("hermes_cli.config"))
    monkeypatch.setattr(config, "load_config", lambda: {"web": {"resilient_extract": {
        "regional_browser_host": explicit, "regional_fetch_host": fetch}}}, raising=False)
    assert load_plugin_settings()["regional_browser_host"] == expected


@pytest.fixture
def multiplex(tmp_path, monkeypatch):
    from contextlib import contextmanager
    import hermes_constants
    from agent import secret_scope

    monkeypatch.setenv('HERMES_OZON_CDP_URL', 'http://127.0.0.1:9224')
    monkeypatch.setenv('HERMES_BROWSER_ACCOUNT_EMAIL', 'launch@example.invalid')
    monkeypatch.setenv('HERMES_LOCAL_BROWSER_CDP_PORT', '9224')

    @contextmanager
    def serve(name, **settings):
        home = tmp_path if name == 'default' else tmp_path / 'profiles' / name
        home.mkdir(parents=True, exist_ok=True)
        from hermes_cli import config
        port = settings.get('HERMES_LOCAL_BROWSER_CDP_PORT')
        monkeypatch.setattr(config, 'load_config', lambda: {'browser': {'cdp_url': f'http://127.0.0.1:{port}'}})
        multi = secret_scope.set_multiplex_context(True)
        token = hermes_constants.set_hermes_home_override(home)
        scope = secret_scope.set_secret_scope(settings, profile_home=str(home))
        try:
            yield home
        finally:
            secret_scope.reset_secret_scope(scope)
            hermes_constants.reset_hermes_home_override(token)
            secret_scope.reset_multiplex_context(multi)
    return serve


def test_ozon_multiplex_timeout_and_janitor_are_bound_to_same_home_and_port(multiplex, monkeypatch):
    from provider import AuthenticatedOzonAdapter
    from ozon_lease_janitor import sweep
    monkeypatch.setattr('provider.time.sleep', lambda _: None)
    url = 'https://www.ozon.ru/product/fixture-123/'
    calls = []
    def runner(command, **kwargs):
        calls.append(kwargs.get('env', {}))
        if 'action' not in json.loads(kwargs['input']):
            raise subprocess.TimeoutExpired(command, 27, stderr=b'OZON_TARGET:AAAA\n')
        assert json.loads(kwargs['input'])['targetId'] == 'AAAA'
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({'closed': len(calls) == 4}).encode())

    async def exercise(name, port):
        calls.clear()
        with multiplex(name, HERMES_LOCAL_BROWSER_CDP_PORT=port) as home:
            adapter = AuthenticatedOzonAdapter(runner=runner)
            rows = await asyncio.to_thread(adapter.extract_many, [url])
            assert rows[url]['error']
            assert len(calls) == 3
            assert all(env.get('HERMES_OZON_CDP_URL') == f'http://127.0.0.1:{port}' for env in calls)
            root = home / 'state/ozon-auth-browser-leases' / f'cdp-{port}'
            pending, = root.glob('*.json')
        with multiplex(name, HERMES_LOCAL_BROWSER_CDP_PORT='9333'):
            assert sweep(authenticated=True, runner=runner) == {'failed': 0}
            assert pending.exists() and len(calls) == 3
        with multiplex(name, HERMES_LOCAL_BROWSER_CDP_PORT=port):
            assert sweep(authenticated=True, runner=runner) == {'failed': 0}
            assert not pending.exists() and len(calls) == 4
            assert all(env['HERMES_HOME'] == str(home) and 'HERMES_BROWSER_ACCOUNT_EMAIL' not in env
                       and 'HERMES_OZON_REMOTE_HOST' not in env and env == calls[0] for env in calls)

    for name, port in [('default', '9226'), ('one', '9223'), ('two', '9224'),
                       ('three', '9222'), ('shared', '9225')]:
        asyncio.run(exercise(name, port))


@pytest.mark.parametrize('settings', [
    {}, {'HERMES_LOCAL_BROWSER_CDP_PORT': '99999'},
    {'HERMES_LOCAL_BROWSER_CDP_PORT': '9223', 'HERMES_OZON_CDP_URL': 'http://127.0.0.1:9224'},
    {'HERMES_LOCAL_BROWSER_CDP_PORT': '9223', 'HERMES_OZON_CDP_URL': 'http://example.org:9223'},
])
def test_ozon_refuses_ambiguous_multiplex_browser_before_io(multiplex, settings):
    from provider import AuthenticatedOzonAdapter
    with multiplex('other', **settings) as home:
        with pytest.raises(ValueError):
            AuthenticatedOzonAdapter(runner=lambda *a, **k: pytest.fail('must not spawn')).sweep_leases()
        assert not (home / 'state').exists()


def test_ozon_rejects_reuse_by_another_profile(multiplex):
    from provider import AuthenticatedOzonAdapter
    with multiplex('owner', HERMES_LOCAL_BROWSER_CDP_PORT='9224') as owner:
        adapter = AuthenticatedOzonAdapter()
    with multiplex('other', HERMES_LOCAL_BROWSER_CDP_PORT='9223'):
        with pytest.raises(ValueError):
            adapter.sweep_leases()
        assert not (owner / 'state').exists()


@pytest.mark.parametrize('configured, expected', [(None, '9228'), ('http://127.0.0.1:9224', '9224')])
def test_ozon_single_profile_compatibility(monkeypatch, configured, expected):
    from provider import AuthenticatedOzonAdapter
    if configured:
        monkeypatch.setenv('HERMES_OZON_CDP_URL', configured)
    else:
        monkeypatch.delenv('HERMES_OZON_CDP_URL', raising=False)
    calls = []
    def runner(command, **kwargs):
        calls.append(kwargs.get('env', {}).get('HERMES_OZON_CDP_URL'))
        return subprocess.CompletedProcess(command, 0, stdout=b'{"closed":true,"error":"login_required"}', stderr=b'')
    AuthenticatedOzonAdapter(runner=runner).extract_many(['https://www.ozon.ru/'])
    assert calls == ['http://127.0.0.1:' + expected] * 2


def test_ozon_config_error_is_terminal_per_url_without_fallback_or_ticket(multiplex, monkeypatch):
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('must not spawn'))
    public = StubBackend('firecrawl')
    provider = ResilientExtractProvider(primary_provider=public, regional_browser_host='local',
        authenticated_extract_domains=['ozon.ru'], human_action_notifier=lambda *_: pytest.fail('no ticket'))
    with multiplex('other'):
        failed, healthy = asyncio.run(provider.extract(['https://www.ozon.ru/', 'https://example.org/']))
        assert failed['error'] and not failed['content']
        assert healthy['content'] and public.calls == ['https://example.org/']


@pytest.mark.parametrize('failure', ['symlink', 'invalid_lease', 'cleanup', 'worker_exit'])
def test_ozon_ownership_failure_never_grants_ticket_or_anonymous_fallback(multiplex, tmp_path, monkeypatch, failure):
    from human_action import HumanActionOutbox
    from provider import AuthenticatedOzonAdapter
    monkeypatch.setattr('provider.time.sleep', lambda _: None)
    url = 'https://www.ozon.ru/product/fixture-123/'
    public = StubBackend('firecrawl')
    outbox = HumanActionOutbox(tmp_path / 'outbox.sqlite', tmp_path / 'kanban.db')

    def runner(command, **kwargs):
        if failure == 'symlink':
            pytest.fail('must not launch with a foreign lease')
        if json.loads(kwargs['input']).get('action') == 'cleanup':
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps({'closed': failure != 'cleanup'}).encode())
        # A nonzero Node exit can represent an unverified close, not an account verdict.
        code = {'cleanup': 'login_required', 'worker_exit': 'auth_unavailable'}.get(failure, failure)
        return subprocess.CompletedProcess(command, int(failure != 'cleanup'),
                                           stdout=json.dumps({'error': code}).encode(), stderr=b'')

    with multiplex('one', HERMES_LOCAL_BROWSER_CDP_PORT='9223') as home:
        root = home / 'state/ozon-auth-browser-leases/cdp-9223'
        if failure == 'symlink':
            root.mkdir(mode=0o700, parents=True)
            (root / ('f' * 32 + '.json')).symlink_to(tmp_path / 'foreign.json')
        provider = ResilientExtractProvider(primary_provider=public, regional_browser_host='local',
            regional_browser_adapter=AuthenticatedOzonAdapter(runner=runner),
            authenticated_extract_domains=['ozon.ru'], human_action_notifier=outbox.enqueue)
        row, = asyncio.run(provider.extract([url]))
        assert public.calls == []
        assert row['error'] and not row['content'] and not row.get('human_action')
        assert not any(outbox.has_active_ticket(url, k) for k in ('auth_unavailable', 'login_required'))
        if failure in ('symlink', 'cleanup'):
            assert list(root.glob('*.json'))


@pytest.mark.parametrize('failure', ['create', 'environment', 'cleanup'])
def test_local_browser_ownership_failure_is_not_an_auth_failure(tmp_path, monkeypatch, failure):
    import importlib.util
    from human_action import HumanActionOutbox
    path = ROOT.parent / 'local_browser/provider.py'
    if not path.exists():
        path = ROOT / 'companions/local_browser/provider.py'
    spec = importlib.util.spec_from_file_location('fixture_browser', path)
    assert spec is not None and spec.loader is not None
    browser = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(browser)

    def reject(*args):
        raise ValueError('unsafe lease')

    if failure == 'create':
        monkeypatch.setattr(browser._tab_lease, 'create_lease', reject)
    elif failure == 'environment':
        monkeypatch.setattr(browser, '_worker_env', reject)
    monkeypatch.setattr(browser._tab_lease, 'reap_lease', lambda _: failure != 'cleanup')

    def run(command, **kwargs):
        if failure != 'cleanup':
            pytest.fail('must not spawn')
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
            'error': 'Login required', 'human_action': 'login_required'}))

    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(browser, '_enqueue_auth_failure', lambda *_: pytest.fail('no ticket'))
    public = StubBackend('firecrawl')
    outbox = HumanActionOutbox(tmp_path / 'outbox.sqlite', tmp_path / 'kanban.db')
    url = 'https://www.google.com/page'
    provider = ResilientExtractProvider(primary_provider=public, secondary_provider=browser.LocalBrowserProvider(),
        authenticated_extract_domains=['google.com'], human_action_notifier=outbox.enqueue)
    row, = asyncio.run(provider.extract([url]))
    assert public.calls == []
    assert row['error'] and not row['content'] and not row.get('human_action')
    assert not outbox.has_active_ticket(url, 'auth_unavailable')


@pytest.mark.parametrize('route', ['legacy-local', 'ssh', 'ephemeral'])
def test_legacy_browser_and_shared_seed_unavailable_under_multiplex(multiplex, route):
    from provider import RegionalBrowserAdapter, EphemeralOzonAdapter
    def forbidden(*args, **kwargs):
        pytest.fail('must not launch legacy CDP or read a shared seed')
    with multiplex('other', HERMES_LOCAL_BROWSER_CDP_PORT='9223'):
        with pytest.raises(ValueError):
            adapter = (EphemeralOzonAdapter(runner=forbidden) if route == 'ephemeral' else
                       RegionalBrowserAdapter(host='fixture@fixture-host', local=route == 'legacy-local',
                                              runner=forbidden))
            adapter.extract_many(['https://www.ozon.ru/'])


@pytest.mark.parametrize('store, options', [('ozon-browser-leases', {}), ('ozon-kz-browser-leases', {'local': True}),
                                            ('ozon-auth-browser-leases', {'authenticated': True})])
def test_janitor_reports_unscoped_leases_but_never_replays_them(multiplex, store, options):
    from ozon_lease_janitor import sweep
    with multiplex('other', HERMES_LOCAL_BROWSER_CDP_PORT='9223') as home:
        root = home / 'state' / store
        root.mkdir(parents=True, mode=0o700)
        lease = root / ('d' * 32 + '.json')
        lease.write_text(json.dumps({'lease':'d' * 32, 'targetId':'AAAA', 'contextId':'AAAA'}))
        assert sweep(runner=lambda *a, **k: pytest.fail('must not spawn'), **options) == {'failed': 1}
        assert lease.exists()


def test_ozon_refuses_aliased_state_before_creating_a_lease(multiplex, tmp_path):
    from provider import AuthenticatedOzonAdapter
    other = tmp_path / 'other'
    other.mkdir()
    with multiplex('one', HERMES_LOCAL_BROWSER_CDP_PORT='9223') as home:
        (home / 'state').symlink_to(other, target_is_directory=True)
        with pytest.raises(ValueError):
            AuthenticatedOzonAdapter().sweep_leases()
    assert not list(other.iterdir())


def test_janitor_never_follows_lease_symlinks(multiplex, tmp_path):
    from ozon_lease_janitor import sweep
    with multiplex('one', HERMES_LOCAL_BROWSER_CDP_PORT='9223') as home:
        root = home / 'state/ozon-auth-browser-leases/cdp-9223'
        root.mkdir(mode=0o700, parents=True)
        other = tmp_path / 'other.json'
        other.write_text(json.dumps({'lease': 'f' * 32, 'targetId': 'AAAA'}))
        (root / ('f' * 32 + '.json')).symlink_to(other)
        assert sweep(authenticated=True, runner=lambda *a, **k: pytest.fail('must not spawn')) == {'failed': 1}
        assert other.exists()
