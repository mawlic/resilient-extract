from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import types
from pathlib import Path

import pytest

if "agent.web_search_provider" not in sys.modules:
    try:
        import agent.web_search_provider  # noqa: F401
    except ModuleNotFoundError:
        agent_module = types.ModuleType("agent")
        web_module = types.ModuleType("agent.web_search_provider")
        setattr(web_module, "WebSearchProvider", type("WebSearchProvider", (), {}))
        setattr(agent_module, "__path__", [])
        sys.modules.setdefault("agent", agent_module)
        sys.modules["agent.web_search_provider"] = web_module

try:
    import agent.web_search_registry  # noqa: F401
except (ImportError, ModuleNotFoundError):
    registry_module = types.ModuleType("agent.web_search_registry")
    setattr(registry_module, "get_provider", lambda _name: None)
    setattr(sys.modules["agent"], "web_search_registry", registry_module)
    sys.modules["agent.web_search_registry"] = registry_module

try:
    import hermes_cli.config  # noqa: F401
except (ImportError, ModuleNotFoundError):
    hermes_cli_module = sys.modules.setdefault("hermes_cli", types.ModuleType("hermes_cli"))
    config_module = types.ModuleType("hermes_cli.config")
    setattr(config_module, "load_config", lambda: {})
    setattr(hermes_cli_module, "config", config_module)
    sys.modules["hermes_cli.config"] = config_module

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from provider import (
    BrowserFallbackAdapter,
    FreeRescueAdapter,
    RegionalFetchAdapter,
    ResilientExtractProvider,
    load_plugin_settings,
)


def test_rate_limit_body_200_escalates_to_owned_local_browser():
    url = "https://news.ycombinator.com/item?id=50321116"
    calls = []

    class Primary:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            calls.append(self.name)
            return [{"url": url, "title": "Hacker News", "content":
                     "Hacker News\nSorry, we're not able to serve your requests this quickly.\nreload"}]

    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            calls.append(self.name)
            return [{"url": url, "title": "Observations from Running Steal My Bitcoin | Hacker News",
                     "content": "Observations from Running Steal My Bitcoin\n"
                     "As promised, here's a writeup about the stuff behind the scenes.",
                     "coverage": "unverified"}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Primary(), secondary_provider=Local(), secondary_backend="local-browser",
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert calls == ["firecrawl", "local-browser"]
    assert "As promised" in row["content"]
    assert row["coverage"] == "unverified" and row["backend_used"] == "local-browser"


def test_tiny_link_only_publisher_shell_retries_authorized_local_browser():
    url = "https://opensource.googleblog.com/2026/10/introducing-elephant-goldfish-model-plugin.html"
    heading = "Introducing the Elephant-Goldfish Model plugin"
    calls = []

    class Primary:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            calls.append(self.name)
            return [{"url": url, "title": heading + " | Google Open Source Blog",
                     "content": f"[.]( {url}#)"}]

    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            calls.append(self.name)
            return [{"url": url, "title": heading + " | Google Open Source Blog",
                     "content": heading + "\nShifting left in the AI coding era\n"
                     + "Design is the new code. " * 40, "coverage": "unverified"}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Primary(), secondary_provider=Local(), secondary_backend="local-browser",
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert calls == ["firecrawl", "local-browser"]
    assert "Shifting left" in row["content"]
    assert row["coverage"] == "unverified"


@pytest.mark.parametrize("shell", [
    "Sorry, we're not able to serve your requests this quickly.\nreload",
    "[.](https://example.org/article#)",
])
def test_two_http_200_shells_never_return_full_or_present_fake_article(shell):
    url = "https://example.org/article"

    class EmptyShell:
        def __init__(self, name):
            self.name = name
        async def extract(self, urls, **kwargs):
            return [{"url": url, "title": "A substantive story about rivers", "content": shell}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=EmptyShell("firecrawl"), secondary_provider=EmptyShell("local-browser"),
        secondary_backend="local-browser", max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["coverage"] == "unverified"
    assert row["content"] == "" and row["error"]


def test_x_live_discussion_bypasses_shared_full_result_cache():
    provider = ResilientExtractProvider(primary_backend='local-browser')
    assert provider.requires_authenticated_origin('https://x.com/TheDeFinvestor/status/2116510912991637934') is True
    assert provider.requires_authenticated_origin('https://example.org/article') is False


def test_x_status_certified_browser_subset_is_full_with_explicit_gate_not_36_replies():
    url = "https://x.com/TheDeFinvestor/status/2116510912991637934"
    cards = [
        {"id": "2116510912991637934", "author": "TheDeFinvestor", "body": "DEX share is growing"},
        {"id": "2116642614585782598", "author": "rektdiomedes", "body": "Wholesome 🤝"},
    ]
    body = ("Post https://x.com/TheDeFinvestor/status/2116510912991637934\nDEX share is growing\n"
            "Reply https://x.com/rektdiomedes/status/2116642614585782598\nWholesome 🤝\n"
            "[Hermes: browser-visible X discussion: 1 ID-backed replies; displayed reply counter: 36 "
            "(not an accessible-reply count); further conversation requires login and was not read.]")

    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            return [{"url": url, "title": "Post / X", "content": body,
                     "backend_used": self.name, "metadata": {"sourceURL": url},
                     "x_ui_certified": True, "x_ui_post_id": cards[0]["id"],
                     "x_ui_cards": cards, "x_ui_reply_count": 1, "x_displayed_replies": 36,
                     "x_login_gated_omitted_conversation": True,
                     "x_ui_remaining_controls": 0, "x_ui_unseen_hidden_cards": 0,
                     "coverage": "full"}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Local(), primary_backend="local-browser",
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["coverage"] == "full" and not row.get("partial")
    assert row["content"] == body and row["x_ui_reply_count"] == 1
    assert row["x_login_gated_omitted_conversation"] is True

def test_x_signed_in_census_certifies_without_login_gate():
    url = "https://x.com/TheDeFinvestor/status/2116510912991637934"
    cards = [
        {"id": "2116510912991637934", "author": "TheDeFinvestor", "body": "DEX share is growing"},
        {"id": "2116642614585782598", "author": "rektdiomedes", "body": "Wholesome 🤝"},
    ]
    body = ("Post https://x.com/TheDeFinvestor/status/2116510912991637934\nDEX share is growing\n"
            "Reply https://x.com/rektdiomedes/status/2116642614585782598\nWholesome 🤝\n"
            "[Hermes: browser-visible X discussion: 1 ID-backed replies; displayed reply counter: 36 "
            "(not an accessible-reply count); signed-in view: every reply visible to this account was read "
            "to the end of the thread.]")

    def local(extra):
        class Local:
            name = "local-browser"
            async def extract(self, urls, **kwargs):
                return [{"url": url, "title": "Post / X", "content": body,
                         "backend_used": self.name, "metadata": {"sourceURL": url, "authenticated": True},
                         "x_ui_certified": True, "x_ui_post_id": cards[0]["id"],
                         "x_ui_cards": cards, "x_ui_reply_count": 1, "x_displayed_replies": 36,
                         "x_login_gated_omitted_conversation": False, "x_ui_remaining_controls": 0,
                         "x_ui_unseen_hidden_cards": 0, "coverage": "full", **extra}]
        return Local()

    run = lambda extra={}: asyncio.run(ResilientExtractProvider(
        primary_provider=local(extra), primary_backend="local-browser",
        max_browser_fallbacks_per_call=0).extract([url]))[0]
    row = run({"x_signed_in": True})
    assert row["coverage"] == "full" and not row.get("partial")
    assert row["x_signed_in"] is True and row["x_login_gated_omitted_conversation"] is False
    # Neither claim, or both at once, is not a completeness claim: never "full".
    assert run({})["coverage"] != "full"
    assert run({"x_signed_in": True, "x_login_gated_omitted_conversation": True})["coverage"] != "full"


def test_x_long_segment_accepts_local_verified_census_without_card_bodies():
    url = "https://x.com/TheDeFinvestor/status/2116510912991637934"
    body = ("Post https://x.com/TheDeFinvestor/status/2116510912991637934\n" +
            "Readable text " * 5000)
    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            return [{"url": url, "title": "Post / X", "content": body[:40000],
                     "backend_used": self.name, "metadata": {"sourceURL": url},
                     "x_ui_certified": True, "x_ui_post_id": "2116510912991637934",
                     "x_ui_reply_count": 1, "x_login_gated_omitted_conversation": True,
                     "x_ui_remaining_controls": 0, "x_ui_unseen_hidden_cards": 0,
                     "content_offset": 0, "content_total_chars": len(body),
                     "content_snapshot": "a" * 64, "coverage": "full"}]
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Local(), primary_backend="local-browser",
        max_browser_fallbacks_per_call=0).extract([url]))[0]
    assert row["coverage"] == "full" and not row.get("partial")
    assert row["content_total_chars"] > len(row["content"])
    assert ResilientExtractProvider._x_coverage({**row, "content_snapshot": "bad"}) == "unverified"
    assert ResilientExtractProvider._x_coverage({**row, "x_ui_remaining_controls": 1}) == "unverified"
    assert ResilientExtractProvider._x_coverage({**row, "metadata": {"sourceURL":
        "https://evil.example/status/2116510912991637934"}}) == "unverified"


def test_x_status_forged_or_incomplete_census_stays_partial():
    url = "https://x.com/TheDeFinvestor/status/2116510912991637934"

    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            return [{"url": url, "title": "Post / X", "content": "Post body and a reply",
                     "coverage": "full", "x_ui_certified": True,
                     "x_login_gated_omitted_conversation": True,
                     "x_ui_reply_count": 36}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Local(), primary_backend="local-browser",
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["coverage"] != "full" and row["partial"] is True


def test_x_status_visible_post_but_unresolved_conversation_never_claims_full():
    url = "https://x.com/TheDeFinvestor/status/2116510912991637934"
    body = ("Post\nThe DeFi Investor\n@TheDeFinvestor\n"
            "The DEX to CEX volume ratio is at ATH.\n"
            "35 replies\nWholesome\nLog in or sign up for X\n"
            "See what’s happening and join the conversation")

    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            return [{"url": url, "title": "The DeFi Investor on X: DEX to CEX | X",
                     "content": body, "coverage": "full"}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Local(), primary_backend="local-browser",
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert "DEX to CEX" in row["content"]
    assert row["coverage"] == "unverified" and row["partial"] is True


def test_publisher_teaser_200_recovers_browser_article_without_full_attestation():
    url = "https://www.techpowerup.com/354351/anthropic-bans-ai-game-clones-and-reverse-engineering-with-claude"
    calls = []

    class Firecrawl:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            calls.append(self.name)
            return [{"url": url, "title": "Anthropic Bans AI Game Clones | TechPowerUp",
                     "content": "Anthropic Bans AI Game Clones\nA new policy affects game makers.\nRead more"}]

    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            calls.append(self.name)
            return [{"url": url, "title": "Anthropic Bans AI Game Clones | TechPowerUp",
                     "content": "Anthropic Bans AI Game Clones\n" +
                     "The rules prohibit recreations but permit original game designs. " * 30,
                     "coverage": "unverified"}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert calls == ["firecrawl", "local-browser"]
    assert "The rules prohibit" in row["content"]
    assert row["coverage"] == "unverified" and row["backend_used"] == "local-browser"


def test_continue_reading_short_teaser_is_not_full():
    url = "https://example.org/article"

    class Teaser:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            return [{"url": url, "title": "A brief preview of a longer story",
                     "content": "A brief preview of the story.\nContinue reading"}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Teaser(), max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["content"] == "" and row["error"] and row["coverage"] == "unverified"


def test_long_x_login_wall_without_post_is_not_full_or_exposed_as_post():
    url = "https://x.com/author/status/2116510912991637934"
    wall = "Log in to X\nContinue with Google\n" + "Join the conversation\n" * 100

    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            return [{"url": url, "title": "Log in to X / X", "content": wall}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Local(), primary_backend="local-browser", max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["content"] == "" and row["coverage"] == "unverified" and row["error"]


def test_shell_browser_escalation_never_invokes_tertiary_paid_backend():
    url = "https://example.org/report"
    calls = []

    class Shell:
        def __init__(self, name):
            self.name = name
        async def extract(self, urls, **kwargs):
            calls.append(self.name)
            return [{"url": url, "title": "Long report on forests",
                     "content": "[.](https://example.org/report#)"}]

    class Tertiary:
        name = "brightdata-unlocker"
        async def extract(self, urls, **kwargs):
            calls.append(self.name)
            return [{"url": url, "content": "paid text"}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Shell("firecrawl"), secondary_provider=Shell("local-browser"),
        secondary_backend="local-browser", tertiary_provider=Tertiary(),
        tertiary_backend="brightdata-unlocker", brightdata_balance_checker=lambda: True,
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert calls == ["firecrawl", "local-browser"]
    assert row["content"] == "" and row["error"]


class StubPrimary:
    name = "firecrawl"

    def is_available(self) -> bool:
        return True

    async def extract(self, urls, **kwargs):
        return [
            {
                "url": urls[0],
                "title": "",
                "content": "",
                "error": "SCRAPE_RETRY_LIMIT: document_antibot",
            }
        ]


class StubBrowser:
    def __init__(self):
        self.calls = []

    def extract_many(self, urls):
        self.calls.extend(urls)
        return {
            urls[0]: {
                "url": urls[0],
                "title": "Recovered",
                "content": "Recovered browser content",
            }
        }


def test_antibot_failure_falls_back_to_browser(caplog):
    browser = StubBrowser()
    provider = ResilientExtractProvider(
        primary_provider=StubPrimary(),
        browser_adapter=browser,
        max_browser_fallbacks_per_call=10,
    )

    with caplog.at_level(logging.WARNING):
        results = asyncio.run(provider.extract(["https://example.com/protected"]))

    assert browser.calls == ["https://example.com/protected"]
    assert results == [
        {
            "url": "https://example.com/protected",
            "title": "Recovered",
            "content": "Recovered browser content",
            "coverage": "full",
            "backend_used": "browser-use",
            "fallback_from": "firecrawl",
            "fallback_reason": "document_antibot",
            "attempted_backends": ["firecrawl", "browser-use"],
        }
    ]
    assert "outcome=success" in caplog.text
    assert "fallback_reason=document_antibot" in caplog.text


def test_firecrawl_error_code_reaches_browser_fallback(caplog):
    class FailedPrimary:
        async def extract(self, urls, **kwargs):
            return [{"url": urls[0], "title": "", "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    browser = StubBrowser()
    provider = ResilientExtractProvider(
        primary_provider=FailedPrimary(),
        browser_adapter=browser,
        max_browser_fallbacks_per_call=1,
    )
    with caplog.at_level(logging.WARNING):
        results = asyncio.run(provider.extract(["https://example.com/protected"]))

    assert browser.calls == ["https://example.com/protected"]
    assert results[0]["backend_used"] == "browser-use"
    assert "outcome=success" in caplog.text


def test_disabled_browser_fallback_logs_terminal_failure(caplog):
    class FailedPrimary:
        async def extract(self, urls, **kwargs):
            return [{"url": urls[0], "title": "", "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    provider = ResilientExtractProvider(
        primary_provider=FailedPrimary(),
        max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        results = asyncio.run(provider.extract(["https://example.com/protected"]))

    assert "browser fallback skipped" in results[0]["error"]
    assert "managed Browser Use disabled" in results[0]["error"]
    assert "limit 0 reached" not in results[0]["error"]
    assert "outcome=failed" in caplog.text
    assert "fallback=skipped" in caplog.text


def test_secondary_recovery_logs_outcome_without_browser(caplog):
    class FailedPrimary:
        async def extract(self, urls, **kwargs):
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    class WorkingSecondary:
        async def extract(self, urls, **kwargs):
            return [{"url": urls[0], "title": "Recovered", "content": "Useful content"}]

    provider = ResilientExtractProvider(
        primary_provider=FailedPrimary(),
        secondary_provider=WorkingSecondary(),
        secondary_backend="brightdata-unlocker",
        max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract(["https://example.com/protected"]))[0]

    assert result["backend_used"] == "brightdata-unlocker"
    assert result["content"] == "Useful content"
    assert "outcome=success" in caplog.text
    assert "fallback=brightdata-unlocker" in caplog.text


def test_secondary_challenge_page_does_not_log_success(caplog):
    class FailedPrimary:
        async def extract(self, urls, **kwargs):
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    class ChallengedSecondary:
        async def extract(self, urls, **kwargs):
            return [{"url": urls[0], "title": "Just a moment", "content": "Checking your browser"}]

    provider = ResilientExtractProvider(
        primary_provider=FailedPrimary(),
        secondary_provider=ChallengedSecondary(),
        secondary_backend="brightdata-unlocker",
        max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract(["https://example.com/protected"]))[0]

    assert result["fallback_reason"] == "bot_challenge_content"
    assert "outcome=success" not in caplog.text
    assert "outcome=failed" in caplog.text


def test_permanent_secondary_failure_still_has_terminal_outcome(caplog):
    class FailedPrimary:
        async def extract(self, urls, **kwargs):
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    class PermanentSecondary:
        async def extract(self, urls, **kwargs):
            return [{"url": urls[0], "content": "", "error": "BRD_AUTH 401: key unavailable"}]

    provider = ResilientExtractProvider(
        primary_provider=FailedPrimary(), secondary_provider=PermanentSecondary(),
        secondary_backend="brightdata-unlocker", max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract(["https://example.com/protected"]))[0]
    assert result["error"]
    assert "outcome=failed" in caplog.text
    assert caplog.text.count("Resilient extract fallback outcome=") == 1
    assert caplog.text.count("Resilient extract final outcome=") == 1


@pytest.mark.parametrize("status", [401, 403, 404])
def test_local_browser_http_denial_is_final_not_a_browser_budget_skip(status, caplog):
    class FailedPrimary:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    class DeniedLocalBrowser:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "", "error": f"Browser HTTP {status}"}]

    class ForbiddenThirdStage:
        def extract_many(self, urls):
            raise AssertionError("permanent denial must not reach a third backend")

    provider = ResilientExtractProvider(
        primary_provider=FailedPrimary(), secondary_provider=DeniedLocalBrowser(),
        secondary_backend="local-browser", browser_adapter=ForbiddenThirdStage(),
        max_browser_fallbacks_per_call=1,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract(["https://example.com/protected"]))[0]
    assert result["error"] == f"Browser HTTP {status}"
    assert result["metadata"]["previous_error"] == "SCRAPE_ALL_ENGINES_FAILED"
    assert result["attempted_backends"] == ["firecrawl", "local-browser"]
    assert "outcome=failed" in caplog.text and "fallback=local-browser" in caplog.text
    assert f"terminal_reason=http_status_{status}" in caplog.text
    assert "fallback=skipped" not in caplog.text


def test_terminal_reason_preserves_safe_worker_code():
    assert ResilientExtractProvider._terminal_reason({
        "error": "Local browser extract failed: worker exited unexpectedly",
        "error_code": "publisher_denial",
    }) == "publisher_denial"
    assert ResilientExtractProvider._terminal_reason({
        "error": "Local browser extract failed: worker exited unexpectedly",
        "error_code": "private/value",
    }) == "unclassified"


def test_final_outcome_preserves_worker_error_code_over_generic_http_error(caplog):
    url = "https://example.org/denied"
    class Worker:
        name = "local-browser"
        async def extract(self, urls, **_kwargs):
            return [{"url": url, "content": "", "error": "Browser HTTP 403",
                     "error_code": "publisher_denial"}]
    with caplog.at_level(logging.WARNING):
        row = asyncio.run(ResilientExtractProvider(
            primary_provider=Worker(), primary_backend="local-browser",
            max_browser_fallbacks_per_call=0,
        ).extract([url]))[0]
    assert row["error_code"] == "publisher_denial"
    assert "terminal_reason=publisher_denial" in caplog.text


@pytest.mark.parametrize("status", [404, 410])
def test_firecrawl_metadata_not_found_is_terminal_without_other_backends(status, caplog):
    url = "https://example.com/missing"

    class MissingPrimary:
        name = "firecrawl"

        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "title": "Page not found", "content": "File not found",
                     "metadata": {"statusCode": status}}]

    class NoRescue:
        name = "local-browser"

        async def extract(self, urls, **_kwargs):
            raise AssertionError("not-found must not request another route")

    provider = ResilientExtractProvider(
        primary_provider=MissingPrimary(), secondary_provider=NoRescue(),
        max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract([url]))[0]
    assert result["error"] == f"HTTP {status}: not found"
    assert result["content"] == ""
    assert result["coverage"] != "full"
    assert result["attempted_backends"] == ["firecrawl"]
    assert f"terminal_reason=http_status_{status}" in caplog.text


def test_github_pages_404_shell_without_status_is_not_full_or_retried():
    url = "https://example.com/missing"

    class Soft404:
        name = "firecrawl"

        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "title": "Page not found · GitHub Pages",
                     "content": "404\n===\n\n**File not found**\n\nThe site configured at this address does not contain the requested file."}]

    class NoRescue:
        name = "local-browser"

        async def extract(self, urls, **_kwargs):
            raise AssertionError("obvious not-found shell is terminal")

    provider = ResilientExtractProvider(primary_provider=Soft404(), secondary_provider=NoRescue(),
                                        max_browser_fallbacks_per_call=0)
    result = asyncio.run(provider.extract([url]))[0]
    assert result["error"] == "HTTP 404: not found"
    assert result["content"] == ""
    assert result["coverage"] != "full"


def test_plain_server_404_shell_without_transport_status_is_terminal():
    url = "https://example.org/official/missing"
    class Missing:
        name = "firecrawl"
        async def extract(self, urls, **_kwargs):
            return [{"url": url, "title": "404 Not Found", "content": "404 Not Found\nnginx"}]
    class NoRescue:
        name = "local-browser"
        async def extract(self, urls, **_kwargs):
            raise AssertionError("definitive server 404 must not trigger alternate backend")

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Missing(), secondary_provider=NoRescue(), secondary_backend="local-browser",
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["error"] == "HTTP 404: not found"
    assert row["content"] == "" and row["coverage"] != "full"
    assert row["attempted_backends"] == ["firecrawl"]


def test_valid_article_mentioning_404_remains_full():
    url = "https://example.com/article"

    class Article:
        name = "firecrawl"

        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "title": "How HTTP 404 works",
                     "content": "An HTTP 404 indicates that a document was not found. This article explains it.",
                     "metadata": {"statusCode": 200}}]

    result = asyncio.run(ResilientExtractProvider(
        primary_provider=Article(), max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert result["coverage"] == "full"
    assert "HTTP 404 indicates" in result["content"]
    assert not result.get("error")


def test_missing_browser_result_logs_failure(caplog):
    class MissingBrowser:
        def extract_many(self, urls):
            return {}

    provider = ResilientExtractProvider(
        primary_provider=StubPrimary(),
        browser_adapter=MissingBrowser(),
        max_browser_fallbacks_per_call=1,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract(["https://example.com/protected"]))[0]

    assert result["error"]
    assert "outcome=failed" in caplog.text


def test_typed_brd_retriable_error_is_fallback_candidate():
    result = {
        "url": "https://www.ozon.ru/search/",
        "title": "",
        "content": "",
        "error": "BRD_RETRIABLE 502: request failed",
    }

    assert ResilientExtractProvider._fallback_reason(result) == "brd_retriable"


def test_legitimate_content_that_mentions_captcha_is_not_rejected():
    result = {
        "url": "https://market.yandex.ru/card/product",
        "title": "Mini PC GMKtec",
        "content": "Product description and internal captcha compatibility note",
    }

    assert ResilientExtractProvider._fallback_reason(result) is None


def test_browser_adapter_reuses_one_session_and_cleans_it_up():
    navigations = []
    evaluations = []
    cleanups = []

    def navigate(url, task_id=None):
        navigations.append((url, task_id))
        return '{"success": true, "title": "Navigation title"}'

    def evaluate(*, expression=None, task_id=None, **_kwargs):
        evaluations.append((expression, task_id))
        url = navigations[-1][0]
        return (
            '{"success": true, "result": '
            '"{\\"title\\": \\"Browser title\\", '
            '\\"url\\": \\"' + url + '\\", '
            '\\"content\\": \\"Useful body text\\"}"}'
        )

    def cleanup(task_id=None):
        cleanups.append(task_id)

    adapter = BrowserFallbackAdapter(
        navigate=navigate,
        evaluate=evaluate,
        cleanup=cleanup,
    )

    results = adapter.extract_many([
        "https://example.com/one",
        "https://example.com/two",
    ])

    assert set(results) == {
        "https://example.com/one",
        "https://example.com/two",
    }
    assert all(item["content"] == "Useful body text" for item in results.values())
    task_ids = {task_id for _, task_id in navigations}
    assert len(task_ids) == 1
    assert {task_id for _, task_id in evaluations} == task_ids
    assert cleanups == [next(iter(task_ids))]


def test_browser_fallback_closes_its_task_tab_even_after_navigation_failure():
    cleanups = []
    observed = []

    def navigate(url, task_id=None):
        observed.append(task_id)
        raise TimeoutError('navigation stalled')

    adapter = BrowserFallbackAdapter(
        navigate=navigate,
        evaluate=lambda **_: (_ for _ in ()).throw(AssertionError('unreachable')),
        cleanup=lambda task_id=None: cleanups.append(task_id),
    )
    result = adapter.extract_many(['https://example.com/unreachable'])
    assert 'navigation stalled' in result['https://example.com/unreachable']['error']
    assert len(observed) == 1 and cleanups == observed


def test_browser_fallback_is_limited_to_ten_urls_and_marks_the_rest():
    urls = [f"https://example.com/protected-{index}" for index in range(12)]

    class BulkPrimary:
        name = "firecrawl"

        def is_available(self):
            return True

        async def extract(self, requested_urls, **_kwargs):
            return [
                {
                    "url": url,
                    "title": "",
                    "content": "",
                    "error": "document_antibot",
                }
                for url in requested_urls
            ]

    class BulkBrowser:
        def __init__(self):
            self.calls = []

        def extract_many(self, requested_urls):
            self.calls.extend(requested_urls)
            return {
                url: {"url": url, "title": "Recovered", "content": "Body"}
                for url in requested_urls
            }

    browser = BulkBrowser()
    provider = ResilientExtractProvider(
        primary_provider=BulkPrimary(),
        browser_adapter=browser,
        max_browser_fallbacks_per_call=10,
    )

    results = asyncio.run(provider.extract(urls))

    assert len(browser.calls) == 10 and len(set(browser.calls)) == 10
    assert sum(not item.get("error") for item in results) == 10
    assert sum("fallback limit 10" in (item.get("error") or "").lower() for item in results) == 2


def test_default_provider_resolves_firecrawl_from_registry(monkeypatch):
    primary = StubPrimary()
    browser = StubBrowser()

    monkeypatch.setattr(
        "agent.web_search_registry.get_provider",
        lambda name: primary if name == "firecrawl" else None,
    )
    provider = ResilientExtractProvider(
        browser_adapter=browser,
        max_browser_fallbacks_per_call=10,
    )

    results = asyncio.run(provider.extract(["https://example.com/protected"]))

    assert results[0]["title"] == "Recovered"
    assert browser.calls == ["https://example.com/protected"]


def test_browser_adapter_rejects_http_status_title():
    adapter = BrowserFallbackAdapter(
        navigate=lambda url, task_id=None: '{"success": true, "title": "403"}',
        evaluate=lambda **_kwargs: (
            '{"success": true, "result": '
            '"{\\"title\\": \\"403\\", '
            '\\"url\\": \\"https://example.com/blocked\\", '
            '\\"content\\": \\"Request could not be completed\\"}"}'
        ),
        cleanup=lambda task_id=None: None,
    )

    result = adapter.extract_many(["https://example.com/blocked"])[
        "https://example.com/blocked"
    ]

    assert "error" in result
    assert "http status" in result["error"].lower()


def test_browser_adapter_rejects_a_challenge_page():
    def navigate(url, task_id=None):
        return '{"success": true, "title": "Just a moment", "bot_detection_warning": "blocked"}'

    def evaluate(*, expression=None, task_id=None, **_kwargs):
        return (
            '{"success": true, "result": '
            '"{\\"title\\": \\"Just a moment\\", '
            '\\"url\\": \\"https://example.com/protected\\", '
            '\\"content\\": \\"Verify you are human\\"}"}'
        )

    adapter = BrowserFallbackAdapter(
        navigate=navigate,
        evaluate=evaluate,
        cleanup=lambda task_id=None: None,
    )

    result = adapter.extract_many(["https://example.com/protected"])

    assert "error" in result["https://example.com/protected"]
    assert "bot detection" in result["https://example.com/protected"]["error"].lower()


def test_plugin_settings_read_primary_and_limit_from_config(monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {
            "web": {
                "resilient_extract": {
                    "primary_backend": "firecrawl",
                    "max_browser_fallbacks_per_call": 10,
                }
            }
        },
    )

    assert load_plugin_settings() == {
        "primary_backend": "firecrawl",
        "authenticated_extract_domains": [],
        "secondary_backend": "",
        "tertiary_backend": "",
        "prefer_secondary_domains": [],
        "prefer_tertiary_domains": [],
        "regional_fetch_host": "",
        "regional_fetch_domains": [],
        "regional_browser_host": "",
        "max_keyless_fallbacks_per_call": 0,
        "per_url_timeout_seconds": 240.0,
        "brightdata_stage_timeout_seconds": 75.0,
        "human_action_target": "",
        "human_action_novnc_url": "",
        "max_browser_fallbacks_per_call": 10,
    }


def test_plugin_settings_enable_only_explicit_regional_and_free_routes(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"web": {"resilient_extract": {
        "primary_backend": "firecrawl", "secondary_backend": "local-browser",
        "tertiary_backend": "", "prefer_tertiary_domains": "ozon.ru,market.yandex.ru",
        "regional_fetch_host": "fixture@fixture-host", "regional_fetch_domains": "cbr.ru,www.cbr.ru",
        "max_keyless_fallbacks_per_call": 5, "max_browser_fallbacks_per_call": 0,
    }}})
    settings = load_plugin_settings()
    assert settings["tertiary_backend"] == ""
    assert settings["prefer_tertiary_domains"] == ["ozon.ru", "market.yandex.ru"]
    assert settings["regional_fetch_domains"] == ["cbr.ru", "www.cbr.ru"]
    assert settings["regional_fetch_host"] == "fixture@fixture-host"
    assert settings["max_keyless_fallbacks_per_call"] == 5


def test_plugin_settings_read_secondary_routing_from_config(monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {
            "web": {
                "resilient_extract": {
                    "primary_backend": "firecrawl",
                    "secondary_backend": "brightdata-unlocker",
                    "prefer_secondary_domains": [
                        "market.yandex.ru",
                        "avito.ru",
                    ],
                    "max_browser_fallbacks_per_call": 7,
                }
            }
        },
    )

    settings = load_plugin_settings()

    assert settings["secondary_backend"] == "brightdata-unlocker"
    assert settings["prefer_secondary_domains"] == [
        "market.yandex.ru",
        "avito.ru",
    ]
    assert settings["max_browser_fallbacks_per_call"] == 7


def test_plugin_registers_resilient_extract_provider():
    entry_path = PLUGIN_DIR / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        "resilient_extract_plugin",
        entry_path,
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    class Context:
        provider = None

        def register_web_search_provider(self, provider):
            self.provider = provider

    context = Context()
    module.register(context)

    assert context.provider is not None
    assert context.provider.name == "resilient-extract"
    assert context.provider.supports_extract()


def test_reddit_atom_uses_direct_free_backend_before_external_extractors():
    class Primary:
        def __init__(self):
            self.calls = []

        def is_available(self):
            return True

        async def extract(self, urls, **_kwargs):
            self.calls.extend(urls)
            return [{"url": url, "title": "Primary", "content": "page"} for url in urls]

    class DirectAtom:
        def __init__(self):
            self.calls = []

        def extract_many(self, urls):
            self.calls.extend(urls)
            return {
                url: {
                    "url": url,
                    "title": "Reddit Atom",
                    "content": "<feed><entry><title>fresh</title></entry></feed>",
                }
                for url in urls
            }

    primary = Primary()
    direct = DirectAtom()
    rss_url = "https://www.reddit.com/r/defi+CryptoCurrency/new/.rss?limit=30"
    normal_url = "https://example.com/page"
    provider = ResilientExtractProvider(
        primary_provider=primary,
        direct_atom_adapter=direct,
        browser_adapter=StubBrowser(),
    )

    results = asyncio.run(provider.extract([rss_url, normal_url]))

    assert direct.calls == []
    assert primary.calls == [normal_url]
    assert results[0]["content"] == ""
    assert "reddit_weekly_archive.py" in results[0]["error"]
    assert results[0]["attempted_backends"] == []
    assert results[1]["backend_used"] == "firecrawl"


def test_browser_adapter_uses_current_lifecycle_cleanup_module(monkeypatch):
    browser_module = types.ModuleType("tools.browser_tool")
    setattr(browser_module, "browser_console", lambda **_kwargs: None)
    setattr(browser_module, "browser_navigate", lambda *_args, **_kwargs: None)
    lifecycle_module = types.ModuleType("tools.browser_tool_lifecycle")
    cleanup = lambda **_kwargs: None
    setattr(lifecycle_module, "cleanup_browser", cleanup)
    monkeypatch.setitem(sys.modules, "tools.browser_tool", browser_module)
    monkeypatch.setitem(sys.modules, "tools.browser_tool_lifecycle", lifecycle_module)

    adapter = BrowserFallbackAdapter()

    assert adapter._cleanup is cleanup


def test_browser_failure_is_reported_with_primary_error():
    class FailedBrowser:
        def extract_many(self, urls):
            return {
                url: {
                    "url": url,
                    "title": "",
                    "content": "",
                    "error": "Browser fallback failed: navigation timeout",
                }
                for url in urls
            }

    provider = ResilientExtractProvider(
        primary_provider=StubPrimary(),
        browser_adapter=FailedBrowser(),
        max_browser_fallbacks_per_call=10,
    )

    result = asyncio.run(provider.extract(["https://example.com/protected"]))[0]

    assert "document_antibot" in result["error"]
    assert "browser fallback failed" in result["error"].lower()


def test_browser_adapter_rejects_empty_document():
    adapter = BrowserFallbackAdapter(
        navigate=lambda url, task_id=None: '{"success": true, "title": ""}',
        evaluate=lambda **_kwargs: (
            '{"success": true, "result": '
            '"{\\"title\\": \\"\\", '
            '\\"url\\": \\"https://example.com/empty\\", '
            '\\"content\\": \\"   \\"}"}'
        ),
        cleanup=lambda task_id=None: None,
    )

    result = adapter.extract_many(["https://example.com/empty"])[
        "https://example.com/empty"
    ]

    assert "error" in result
    assert "empty" in result["error"].lower()


def test_protected_domain_prefers_secondary_backend():
    class RecordingProvider:
        def __init__(self, name, title):
            self.name = name
            self.title = title
            self.calls = []

        def is_available(self):
            return True

        def supports_extract(self):
            return True

        async def extract(self, urls, **_kwargs):
            self.calls.extend(urls)
            return [
                {"url": url, "title": self.title, "content": f"{self.title} body"}
                for url in urls
            ]

    primary = RecordingProvider("firecrawl", "Primary")
    secondary = RecordingProvider("brightdata-unlocker", "Unlocker")
    browser = StubBrowser()
    provider = ResilientExtractProvider(
        primary_provider=primary,
        secondary_provider=secondary,
        secondary_backend="brightdata-unlocker",
        prefer_secondary_domains=["market.yandex.ru"],
        brightdata_balance_checker=lambda: True,
        browser_adapter=browser,
    )

    result = asyncio.run(
        provider.extract(["https://market.yandex.ru/card/product"])
    )[0]

    assert primary.calls == []
    assert secondary.calls == ["https://market.yandex.ru/card/product"]
    assert browser.calls == []
    assert result["backend_used"] == "brightdata-unlocker"
    assert result["attempted_backends"] == ["brightdata-unlocker"]


def test_protected_domain_unsupported_by_secondary_uses_primary():
    class UnsupportedSecondary:
        name = "brightdata-unlocker"

        def is_available(self):
            return True

        def supports_extract(self):
            return True

        async def extract(self, urls, **_kwargs):
            return [
                {
                    "url": url,
                    "title": "",
                    "content": "",
                    "error": "BRD_PERMANENT 400: this endpoint is not supported",
                }
                for url in urls
            ]

    class SuccessfulPrimary:
        name = "firecrawl"

        def __init__(self):
            self.calls = []

        def is_available(self):
            return True

        def supports_extract(self):
            return True

        async def extract(self, urls, **_kwargs):
            self.calls.extend(urls)
            return [
                {"url": url, "title": "Primary", "content": "Primary content"}
                for url in urls
            ]

    primary = SuccessfulPrimary()
    provider = ResilientExtractProvider(
        primary_provider=primary,
        secondary_provider=UnsupportedSecondary(),
        secondary_backend="brightdata-unlocker",
        prefer_secondary_domains=["travel.yandex.ru"],
        brightdata_balance_checker=lambda: True,
    )

    result = asyncio.run(
        provider.extract(["https://travel.yandex.ru/hotels/moscow/"])
    )[0]

    assert primary.calls == ["https://travel.yandex.ru/hotels/moscow/"]
    assert result["backend_used"] == "firecrawl"
    assert result["fallback_from"] == "brightdata-unlocker"
    assert result["fallback_reason"] == "provider_unsupported"


def test_primary_captcha_falls_back_to_secondary_before_browser():
    class SuccessfulSecondary:
        name = "brightdata-unlocker"

        def __init__(self):
            self.calls = []

        def is_available(self):
            return True

        def supports_extract(self):
            return True

        async def extract(self, urls, **_kwargs):
            self.calls.extend(urls)
            return [
                {"url": url, "title": "Unlocked", "content": "Useful unlocked page"}
                for url in urls
            ]

    secondary = SuccessfulSecondary()
    browser = StubBrowser()
    provider = ResilientExtractProvider(
        primary_provider=StubPrimary(),
        secondary_provider=secondary,
        secondary_backend="brightdata-unlocker",
        brightdata_balance_checker=lambda: True,
        browser_adapter=browser,
    )

    result = asyncio.run(provider.extract(["https://example.com/protected"]))[0]

    assert secondary.calls == ["https://example.com/protected"]
    assert browser.calls == []
    assert result["backend_used"] == "brightdata-unlocker"
    assert result["fallback_from"] == "firecrawl"
    assert result["fallback_reason"] == "document_antibot"
    assert result["attempted_backends"] == ["firecrawl", "brightdata-unlocker"]


def test_permanent_secondary_error_stops_before_browser():
    class PermanentSecondary:
        name = "brightdata-unlocker"

        def is_available(self):
            return True

        def supports_extract(self):
            return True

        async def extract(self, urls, **_kwargs):
            return [
                {
                    "url": url,
                    "title": "",
                    "content": "",
                    "error": "BRD_PERMANENT 400: endpoint is not supported",
                }
                for url in urls
            ]

    browser = StubBrowser()
    provider = ResilientExtractProvider(
        primary_provider=StubPrimary(),
        secondary_provider=PermanentSecondary(),
        secondary_backend="brightdata-unlocker",
        brightdata_balance_checker=lambda: True,
        browser_adapter=browser,
    )

    result = asyncio.run(provider.extract(["https://example.com/protected"]))[0]

    assert browser.calls == []
    assert result["backend_used"] == "brightdata-unlocker"
    assert "BRD_PERMANENT 400" in result["error"]
    assert result["attempted_backends"] == ["firecrawl", "brightdata-unlocker"]


def test_primary_successful_captcha_page_falls_back_to_browser():
    class CaptchaPrimary:
        name = "firecrawl"

        def is_available(self):
            return True

        async def extract(self, urls, **_kwargs):
            return [
                {
                    "url": urls[0],
                    "title": "Вы не робот?",
                    "content": "Подтвердите, что запросы отправляли вы, а не робот",
                }
            ]

    browser = StubBrowser()
    provider = ResilientExtractProvider(
        primary_provider=CaptchaPrimary(),
        browser_adapter=browser,
        max_browser_fallbacks_per_call=1,
    )

    result = asyncio.run(provider.extract(["https://market.yandex.ru/card/1"]))[0]

    assert browser.calls == ["https://market.yandex.ru/card/1"]
    assert result["backend_used"] == "browser-use"
    assert result["fallback_reason"] == "bot_challenge_content"


def test_primary_success_has_backend_telemetry():
    class SuccessfulPrimary:
        def is_available(self):
            return True

        def supports_extract(self):
            return True

        async def extract(self, urls, **_kwargs):
            return [
                {"url": urls[0], "title": "Primary", "content": "Primary body"}
            ]

    provider = ResilientExtractProvider(primary_provider=SuccessfulPrimary())
    result = asyncio.run(provider.extract(["https://example.com/primary"]))[0]

    assert result["backend_used"] == "firecrawl"
    assert result["fallback_from"] is None
    assert result["fallback_reason"] is None


def test_reddit_thread_login_shell_is_not_accepted_as_comments():
    result = {
        "url": "https://www.reddit.com/r/programming/comments/abc123/story/",
        "title": "Welcome to Reddit",
        "content": "Log In\nSign Up\nJoin the conversation\nContinue with Email",
    }
    assert ResilientExtractProvider._fallback_reason(result) == "reddit_comments_missing"


def test_reddit_thread_with_actual_comment_section_is_accepted():
    result = {
        "url": "https://www.reddit.com/r/programming/comments/abc123/story/",
        "title": "Story : r/programming",
        "content": "Story\nComments Section\nu/reader\nThis is a real reply.\n8 more replies",
    }
    assert ResilientExtractProvider._fallback_reason(result) is None


def test_x_post_login_shell_is_not_accepted_as_post():
    result = {
        "url": "https://x.com/someone/status/123456789",
        "title": "Log in to X / X",
        "content": "Sign in to X\nSign in with Google\nCreate account\nTerms of Service",
    }
    assert ResilientExtractProvider._fallback_reason(result) == "login_shell"


def test_challenge_phrase_in_article_body_is_not_a_challenge():
    result = {
        "url": "https://example.org/news/story",
        "title": "Security analysis",
        "content": "Substantive article with background and verified examples. " * 20 + "The sample error said access denied, but was resolved.",
    }
    assert ResilientExtractProvider._fallback_reason(result) is None


def test_disabled_paid_browser_not_advertised_in_provider_name():
    provider = ResilientExtractProvider(
        primary_provider=StubPrimary(), secondary_backend="local-browser",
        max_browser_fallbacks_per_call=0,
    )
    assert "local-browser" in provider.display_name
    assert "Browser Use" not in provider.display_name


def test_partial_local_browser_upgraded_only_by_matching_longer_free_original_url():
    url = "https://example.org/report"
    opening = "This report documents the river restoration project and its measured ecological outcomes over several seasons. " * 3
    calls = []

    class Primary:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            calls.append(("firecrawl", urls[0]))
            return [{"url": url, "error": "SCRAPE_ALL_ENGINES_FAILED", "content": ""}]

    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            calls.append(("local-browser", urls[0]))
            return [{"url": url, "title": "River restoration report", "content": opening,
                     "coverage": "unverified"}]

    class Free:
        def extract_many(self, urls):
            calls.append(("free", urls[0]))
            return {url: {"url": url, "title": "River restoration report",
                          "content": opening + "The final survey confirmed native species recovery. " * 8,
                          "backend_used": "keyless-official"}}

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Primary(), secondary_provider=Local(), secondary_backend="local-browser",
        free_rescue_adapter=Free(), max_keyless_fallbacks_per_call=1,
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert calls == [("firecrawl", url), ("local-browser", url), ("free", url)]
    assert "final survey" in row["content"]
    assert row["coverage"] == "partial" and row["partial"] is True
    assert row["fallback_from"] == "local-browser"
    assert row["fallback_reason"] == "incomplete_local_browser"
    assert row["attempted_backends"] == ["firecrawl", "local-browser", "keyless-official"]
    assert row["metadata"]["original_url"] == url


def test_partial_local_browser_kept_when_free_result_cannot_validate_article_identity():
    url = "https://example.org/report"
    opening = "The investigation details a specific environmental restoration program and its unexpected results. " * 3
    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            return [{"url": url, "title": "Environmental investigation", "content": opening,
                     "coverage": "unverified"}]
    class Free:
        def extract_many(self, urls):
            return {url: {"url": url, "title": "Different article", "content": "Unrelated content. " * 100,
                          "backend_used": "keyless-other"}}
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Local(), primary_backend="local-browser", free_rescue_adapter=Free(),
        max_keyless_fallbacks_per_call=1, max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["content"] == opening
    assert row["coverage"] == "unverified"
    assert row["attempted_backends"] == ["local-browser", "keyless-other"]


@pytest.mark.parametrize("metadata", [
    {"finalURL": "https://accounts.google.com/private"},
    {"sourceURL": "https://other.example.org/article"},
])
def test_partial_local_browser_never_rescues_redirected_or_protected_body(metadata):
    url = "https://example.org/report"
    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            return [{"url": url, "title": "Report", "content": "Sensitive article text " * 30,
                     "coverage": "partial", "metadata": metadata}]
    calls = []
    class Forbidden:
        def extract_many(self, urls):
            calls.extend(urls)
            raise AssertionError("a redirected local body cannot authorize third-party rescue")
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Local(), primary_backend="local-browser",
        authenticated_extract_domains=["google.com"], free_rescue_adapter=Forbidden(),
        max_keyless_fallbacks_per_call=1, max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert calls == []
    assert row["attempted_backends"] == ["local-browser"]


def test_partial_local_browser_upgrade_respects_shared_free_budget_across_batch():
    urls = ["https://example.org/one", "https://example.org/two"]
    called = []
    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            return [{"url": urls[0], "title": "A report", "content": "Article opening paragraph " * 30,
                     "coverage": "unverified"}]
    class Free:
        def extract_many(self, urls):
            called.extend(urls)
            return {}
    rows = asyncio.run(ResilientExtractProvider(
        primary_provider=Local(), primary_backend="local-browser", free_rescue_adapter=Free(),
        max_keyless_fallbacks_per_call=1, max_browser_fallbacks_per_call=0,
    ).extract(urls))
    assert len(called) == 1 and called[0] in urls
    assert all(row["coverage"] == "unverified" for row in rows)


def test_public_partial_redirect_to_authenticated_origin_drops_body_before_rescue():
    url = "https://example.org/landing"
    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            return [{"url": url, "title": "Account document", "content": "PRIVATE ACCOUNT TEXT",
                     "coverage": "unverified", "raw_content": "PRIVATE RAW TEXT",
                     "metadata": {"sourceURL": url, "finalURL": "https://mail.google.com/private"}}]
    class Forbidden:
        def extract_many(self, urls):
            raise AssertionError("public rescue must not see a protected redirect")
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Local(), primary_backend="local-browser",
        authenticated_extract_domains=["google.com"], free_rescue_adapter=Forbidden(),
        max_keyless_fallbacks_per_call=1, max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["content"] == row["raw_content"] == ""
    assert row["error"] == "Public extraction redirected to authenticated origin"
    assert row["coverage"] != "full"


def test_policy_denial_on_reuters_original_url_never_searches_syndication():
    url = REUTERS_URL
    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            return [{"url": urls[0], "content": "private content", "coverage": "unverified",
                     "metadata": {"finalURL": "https://mail.google.com/private"}}]
        def supports_search(self):
            return True
        def search(self, *args, **kwargs):
            raise AssertionError("a policy denial must not search or rescue")
    class NoRescue:
        def extract_many(self, urls):
            raise AssertionError("a policy denial must not use keyless rescue")
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Local(), primary_backend="local-browser",
        secondary_provider=Local(), secondary_backend="local-browser",
        authenticated_extract_domains=["google.com"], free_rescue_adapter=NoRescue(),
        max_keyless_fallbacks_per_call=1, max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["blocked_by_policy"] is True
    assert row["attempted_backends"] == ["local-browser"]


def test_nominal_success_consent_shell_and_status_page_need_fallback():
    consent = {"url": "https://example.org/article", "title": "Consent Required",
               "content": "Accept cookies to continue. Manage preferences."}
    forbidden = {"url": "https://example.org/article", "title": "Forbidden",
                 "content": "A generic error page", "status_code": 403}
    assert ResilientExtractProvider._fallback_reason(consent) == "login_shell"
    assert ResilientExtractProvider._fallback_reason(forbidden) == "http_status_403"


def test_article_discussing_consent_is_not_a_login_shell():
    article = {"url": "https://example.org/article", "title": "Consent Required",
               "content": "An actual report with evidence and policy context. " * 35}
    assert ResilientExtractProvider._fallback_reason(article) is None


def test_reddit_login_shell_fails_closed_without_other_backend(caplog):
    class LocalLogin:
        name = "local-browser"
        def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "title": "Welcome to Reddit", "content": "Log In\nSign Up\nContinue with Email"}]

    class FirecrawlComments:
        def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "title": "Story : r/programming", "content": "Comments Section\nu/reader\nA substantive reply"}]

    url = "https://www.reddit.com/r/programming/comments/abc123/story/"
    provider = ResilientExtractProvider(
        primary_provider=FirecrawlComments(), secondary_provider=LocalLogin(),
        secondary_backend="local-browser", prefer_secondary_domains=["reddit.com"],
        max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract([url]))[0]
    assert result["backend_used"] == "local-browser"
    assert result["attempted_backends"] == ["local-browser"]
    assert result["error"]
    assert result["coverage"] == "unverified"
    assert "outcome=success" not in caplog.text


REUTERS_URL = "https://www.reuters.com/world/us-commodities-regulator-proposes-new-federal-crypto-oversight-rules-2026-10-05/"
CNA_URL = "https://www.channelnewsasia.com/business/us-commodities-regulator-proposes-new-federal-crypto-oversight-rules-6433926"
FT_URL = "https://www.ft.com/content/052610c5-22b4-4dd4-932e-b7f9f0628b6a"


class BlockedNewsPrimary:
    async def extract(self, urls, **_kwargs):
        return [{"url": url, "title": "", "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"} for url in urls]


class NewsLocalBrowser:
    def __init__(self, *, attribution="Source: Reuters"):
        self.searches = []
        self.extractions = []
        self.attribution = attribution

    def supports_search(self):
        return True

    def extract(self, urls, **_kwargs):
        self.extractions.extend(urls)
        results = []
        for url in urls:
            if url == CNA_URL:
                results.append({"url": url, "title": "US commodities regulator proposes new federal crypto oversight rules - CNA",
                                "content": "05 Oct 2026\n" + "Oct 5: The US commodities regulator proposed a federal framework. " * 20 + "\n" + self.attribution})
            else:
                results.append({"url": url, "title": "", "content": "", "error": "Browser HTTP 401"})
        return results

    def search(self, query, limit=5):
        self.searches.append(query)
        return {"success": True, "data": {"web": [{"url": CNA_URL, "title": "US commodities regulator proposes new federal crypto oversight rules", "description": "Reuters"}]}}


def test_blocked_reuters_recovers_only_attributed_matching_syndication(caplog):
    browser = NewsLocalBrowser()
    provider = ResilientExtractProvider(
        primary_provider=BlockedNewsPrimary(), secondary_provider=browser,
        secondary_backend="local-browser", max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract([REUTERS_URL]))[0]
    assert browser.extractions == [REUTERS_URL, CNA_URL]
    assert len(browser.searches) == 1
    assert result["url"] == REUTERS_URL
    assert result["metadata"]["original_url"] == REUTERS_URL
    assert result["metadata"]["sourceURL"] == REUTERS_URL
    assert result["metadata"]["syndicated_url"] == CNA_URL
    assert result["metadata"]["attribution"] == "Reuters"
    assert result["partial"] is True and result["coverage"] == "partial"
    assert result["metadata"]["coverage"] == "syndicated_article"
    assert result["attempted_backends"] == ["firecrawl", "local-browser", "syndication"]
    from tools.web_tools_extract import _align_extract_results
    aligned = _align_extract_results([REUTERS_URL], [result])[0]
    assert aligned["content"] == result["content"]
    assert aligned["metadata"]["syndicated_url"] == CNA_URL
    assert "outcome=partial" in caplog.text and "fallback=syndication" in caplog.text
    assert f"source_url={CNA_URL}" in caplog.text


def test_reuters_rejects_photo_credit_without_article_attribution(caplog):
    browser = NewsLocalBrowser(attribution="REUTERS/Photo credit")
    provider = ResilientExtractProvider(
        primary_provider=BlockedNewsPrimary(), secondary_provider=browser,
        secondary_backend="local-browser", max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract([REUTERS_URL]))[0]
    assert result["error"]
    assert result["url"] == REUTERS_URL
    assert "outcome=success" not in caplog.text


def test_reuters_rejects_syndication_with_wrong_date():
    class StaleBrowser(NewsLocalBrowser):
        def extract(self, urls, **_kwargs):
            results = super().extract(urls, **_kwargs)
            for result in results:
                result["content"] = result["content"].replace("05 Oct 2026", "05 Oct 2025")
            return results

    provider = ResilientExtractProvider(
        primary_provider=BlockedNewsPrimary(), secondary_provider=StaleBrowser(),
        secondary_backend="local-browser", max_browser_fallbacks_per_call=0,
    )
    result = asyncio.run(provider.extract([REUTERS_URL]))[0]
    assert result["url"] == REUTERS_URL
    assert result["error"]


def test_ft_paywall_shell_is_not_accepted_as_article():
    assert ResilientExtractProvider._fallback_reason({
        "url": FT_URL, "title": "Subscribe to read",
        "content": "Nvidia in talks to acquire US ‘open’ model start-up Reflection AI\nSubscribe to unlock this article\n" + "Digital subscription offers. " * 50,
    }) == "paywall"


def test_ft_secondary_paywall_shell_is_not_counted_as_full_recovery(caplog):
    class PaywallBrowser(NewsLocalBrowser):
        def extract(self, urls, **_kwargs):
            return [{"url": url, "title": "Subscribe to read",
                     "content": "Nvidia in talks to acquire Reflection AI\nSubscribe to unlock this article\n" + "Subscription offers. " * 70} for url in urls]

        def search(self, query, limit=5):
            return {"success": False, "data": {"web": []}}

    provider = ResilientExtractProvider(
        primary_provider=BlockedNewsPrimary(), secondary_provider=PaywallBrowser(),
        secondary_backend="local-browser", max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract([FT_URL]))[0]
    assert result["fallback_reason"] == "paywall"
    assert "outcome=success" not in caplog.text
    assert "outcome=failed" in caplog.text


def test_ft_late_subscription_shell_cannot_be_returned_as_full_article():
    url = FT_URL
    class Shell:
        name = "firecrawl"
        async def extract(self, urls, **_kwargs):
            return [{"url": url, "title": "A report on monetary policy | Financial Times",
                     "content": "A report on monetary policy\n" + "Newsletter and offers. " * 25 +
                     "\nSubscribe to unlock this article\nChoose your plan\n"}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Shell(), max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["coverage"] != "full" and row.get("error")
    assert "Subscribe to unlock this article" not in row["content"]


def test_ft_search_preview_is_explicitly_partial_not_full_recovery(caplog):
    class FTBrowser(NewsLocalBrowser):
        def extract(self, urls, **_kwargs):
            self.extractions.extend(urls)
            return [{"url": url, "title": "", "content": "", "error": "Browser HTTP 403"} for url in urls]

        def search(self, query, limit=5):
            self.searches.append(query)
            return {"success": True, "data": {"web": [{
                "url": FT_URL + "?syn-abc=1", "title": "Nvidia in talks to acquire US 'open' model start-up ...",
                "description": "2 days ago — Nvidia is in talks to acquire or deepen its investment in US start-up Reflection AI, a developer of open-weight models. Read more",
            }]}}

    browser = FTBrowser()
    provider = ResilientExtractProvider(
        primary_provider=BlockedNewsPrimary(), secondary_provider=browser,
        secondary_backend="local-browser", max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract([FT_URL]))[0]
    assert result["partial"] is True
    assert result["metadata"]["coverage"] == "search_snippet_only"
    assert result["metadata"]["sourceURL"] == FT_URL
    assert "full article was not retrieved" in result["content"].lower()
    assert "Reflection AI" in result["content"]
    assert "outcome=partial" in caplog.text
    assert "outcome=success" not in caplog.text


def test_unrelated_blocked_url_does_not_search_for_news():
    browser = NewsLocalBrowser()
    provider = ResilientExtractProvider(
        primary_provider=BlockedNewsPrimary(), secondary_provider=browser,
        secondary_backend="local-browser", max_browser_fallbacks_per_call=0,
    )
    result = asyncio.run(provider.extract(["https://example.org/story"]))[0]
    assert result["error"]
    assert browser.searches == []


def test_generic_url_reaches_configured_brightdata_after_free_backends(caplog):
    calls = []

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            calls.extend(("firecrawl", url) for url in urls)
            return [{"url": url, "error": "SCRAPE_ALL_ENGINES_FAILED", "content": ""} for url in urls]

    class Local:
        def extract(self, urls, **_kwargs):
            calls.extend(("local-browser", url) for url in urls)
            return [{"url": url, "error": "Local browser extract failed: navigation_timeout", "content": ""} for url in urls]

    class Unlocker:
        async def extract(self, urls, **_kwargs):
            calls.extend(("brightdata-unlocker", url) for url in urls)
            return [{"url": url, "title": "Article", "content": "Complete article body"} for url in urls]

    url = "https://publisher.example/article"
    provider = ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        tertiary_provider=Unlocker(), tertiary_backend="brightdata-unlocker",
        max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(provider.extract([url]))[0]

    assert calls == [("firecrawl", url), ("local-browser", url), ("brightdata-unlocker", url)]
    assert result["backend_used"] == "brightdata-unlocker"
    assert result["attempted_backends"] == ["firecrawl", "local-browser", "brightdata-unlocker"]
    assert result["metadata"]["previous_error"] == "Local browser extract failed: navigation_timeout"
    assert caplog.text.count("outcome=success") == 1


def test_marketplace_uses_existing_unlocker_and_structured_collectors_first():
    calls = []

    class Forbidden:
        async def extract(self, urls, **_kwargs):
            raise AssertionError("successful marketplace collector must not call another backend")

    class Unlocker:
        async def extract(self, urls, **_kwargs):
            calls.extend(urls)
            return [{"url": url, "title": "Product", "content": "Product card with real offer",
                     "metadata": {"sourceURL": url, "collector": "existing-provider"}} for url in urls]

    url = "https://market.yandex.ru/card/product-123"
    provider = ResilientExtractProvider(
        primary_provider=Forbidden(), secondary_provider=Forbidden(), secondary_backend="local-browser",
        tertiary_provider=Unlocker(), tertiary_backend="brightdata-unlocker",
        prefer_tertiary_domains=["market.yandex.ru", "ozon.ru"], max_browser_fallbacks_per_call=0,
    )
    result = asyncio.run(provider.extract([url]))[0]
    assert calls == [url]
    assert result["backend_used"] == "brightdata-unlocker"
    assert result["attempted_backends"] == ["brightdata-unlocker"]
    assert result["metadata"]["collector"] == "existing-provider"


@pytest.mark.parametrize("url", [
    "https://market.yandex.ru/card/product-123",
    "https://www.ozon.ru/product/sku-123/",
    "https://www.wildberries.ru/catalog/123/detail.aspx",
    "https://www.avito.ru/moskva/nastolnye_kompyutery/mini_pk_123456789",
])
def test_authorized_local_browser_wins_marketplace_over_overlapping_brightdata_preference(url):
    calls = []

    class Other:
        async def extract(self, urls, **_kwargs):
            calls.append("other")
            return [{"url": urls[0], "content": "public listing"}]

    class Local:
        async def extract(self, urls, **_kwargs):
            calls.append("local-browser")
            return [{"url": urls[0], "content": "Authorized account product page"}]

    domains = ["market.yandex.ru", "ozon.ru", "wildberries.ru", "avito.ru"]
    result = asyncio.run(ResilientExtractProvider(
        primary_provider=Other(), secondary_provider=Local(), secondary_backend="local-browser",
        tertiary_provider=Other(), tertiary_backend="brightdata-unlocker",
        prefer_secondary_domains=domains, prefer_tertiary_domains=domains,
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert calls == ["local-browser"]
    assert result["content"] == "Authorized account product page"
    assert result["backend_used"] == "local-browser"
    assert result["attempted_backends"] == ["local-browser"]


def test_marketplace_brightdata_only_after_local_and_firecrawl_fail():
    calls = []

    class Local:
        async def extract(self, urls, **_kwargs):
            calls.append("local-browser")
            return [{"url": urls[0], "content": "", "error": "navigation_timeout"}]

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            calls.append("firecrawl")
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    class Unlocker:
        async def extract(self, urls, **_kwargs):
            calls.append("brightdata-unlocker")
            return [{"url": urls[0], "content": "Public product card fallback"}]

    url = "https://www.ozon.ru/product/sku-123/"
    result = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        tertiary_provider=Unlocker(), tertiary_backend="brightdata-unlocker",
        prefer_secondary_domains=["ozon.ru"], prefer_tertiary_domains=["ozon.ru"],
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert calls == ["local-browser", "firecrawl", "brightdata-unlocker"]
    assert result["backend_used"] == "brightdata-unlocker"
    assert result["attempted_backends"] == calls


def test_marketplace_unlocker_failure_falls_through_to_firecrawl_without_repeating_unlocker():
    calls = []

    class Unlocker:
        async def extract(self, urls, **_kwargs):
            calls.append("brightdata-unlocker")
            return [{"url": url, "content": "", "error": "BRD_RETRIABLE 502: challenge"} for url in urls]

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            calls.append("firecrawl")
            return [{"url": url, "title": "Product", "content": "Confirmed product card"} for url in urls]

    class Local:
        async def extract(self, urls, **_kwargs):
            raise AssertionError("working Firecrawl must stop the route")

    url = "https://www.ozon.ru/product/sku-123"
    provider = ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        tertiary_provider=Unlocker(), tertiary_backend="brightdata-unlocker",
        prefer_tertiary_domains=["ozon.ru"], max_browser_fallbacks_per_call=0,
    )
    result = asyncio.run(provider.extract([url]))[0]
    assert calls == ["brightdata-unlocker", "firecrawl"]
    assert result["content"] == "Confirmed product card"
    assert result["attempted_backends"] == ["brightdata-unlocker", "firecrawl"]


def test_mixed_batch_retries_only_failed_member_in_provider_order():
    calls = []

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            calls.append(("firecrawl", list(urls)))
            return [{"url": url, "content": "Full source body" if url.endswith("/ok") else "",
                     **({} if url.endswith("/ok") else {"error": "SCRAPE_ALL_ENGINES_FAILED"})} for url in urls]

    class Local:
        def extract(self, urls, **_kwargs):
            calls.append(("local-browser", list(urls)))
            return [{"url": url, "content": "", "error": "navigation_timeout"} for url in urls]

    class Unlocker:
        async def extract(self, urls, **_kwargs):
            calls.append(("brightdata-unlocker", list(urls)))
            return [{"url": url, "content": "Restored article"} for url in urls]

    urls = ["https://example.org/ok", "https://example.org/blocked"]
    provider = ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        tertiary_provider=Unlocker(), tertiary_backend="brightdata-unlocker",
        max_browser_fallbacks_per_call=0,
    )
    results = asyncio.run(provider.extract(urls))
    assert [r["url"] for r in results] == urls
    assert [r["content"] for r in results] == ["Full source body", "Restored article"]
    assert len(calls) == 4
    assert ("firecrawl", urls[:1]) in calls and ("firecrawl", urls[1:]) in calls
    assert ("local-browser", urls[1:]) in calls
    assert ("brightdata-unlocker", urls[1:]) in calls


def test_regional_route_fetches_cbr_article_via_fixed_readonly_ssh_without_other_backends():
    import subprocess
    import shlex
    commands = []

    def runner(command, **kwargs):
        commands.append((command, kwargs))
        if "getent" in command[-1]:
            return subprocess.CompletedProcess(command, 0, stdout=b'198.19.55.29 STREAM cbr.ru\n', stderr=b'')
        return subprocess.CompletedProcess(command, 0,
            stdout=b'<html><head><title>CBR press event</title></head><body><main><h1>Bank of Russia</h1><p>Official press release body.</p></main></body></html>',
            stderr=b'')

    url = "https://cbr.ru/press/event/?id=32894"
    regional = RegionalFetchAdapter(host="fixture@fixture-host", runner=runner)

    class Forbidden:
        async def extract(self, urls, **_kwargs):
            raise AssertionError("successful regional route must not call Firecrawl/CDP")

    provider = ResilientExtractProvider(
        primary_provider=Forbidden(), secondary_provider=Forbidden(), secondary_backend="local-browser",
        regional_fetch_adapter=regional, regional_fetch_domains=["cbr.ru"],
        max_browser_fallbacks_per_call=0,
    )
    result = asyncio.run(provider.extract([url]))[0]
    assert result["backend_used"] == "regional-fetch"
    assert result["attempted_backends"] == ["regional-fetch"]
    assert "Official press release body" in result["content"]
    command, kwargs = commands[-1]
    assert command[0] == "ssh" and command[-2] == "fixture@fixture-host"
    assert "StrictHostKeyChecking=yes" in command
    assert "ClearAllForwardings=yes" in command
    assert shlex.split(command[-1])[:2] == ["/usr/bin/curl", "-q"]
    assert "cbr.ru:443:198.19.55.29" in shlex.split(command[-1])
    assert shlex.split(command[-1])[-1] == url
    assert kwargs["timeout"] <= 25


def test_regional_route_rejects_non_allowlisted_hosts_before_ssh():
    def forbidden(*_args, **_kwargs):
        raise AssertionError("non-allowlisted host must not reach SSH")

    adapter = RegionalFetchAdapter(host="fixture@fixture-host", runner=forbidden)
    for url in ["http://cbr.ru/press/event/", "https://cbr.ru.evil.test/",
                "https://127.0.0.1/private", "https://user@cbr.ru/press/event/",
                "https://cbr.ru:bad/press/event/"]:
        assert adapter.extract_many([url])[url]["error"]


def test_regional_route_refuses_private_remote_dns_before_curl():
    import subprocess
    commands = []

    def runner(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=b'127.0.0.1 STREAM cbr.ru\n', stderr=b'')

    url = "https://cbr.ru/press/event/?id=32894"
    result = RegionalFetchAdapter(host="fixture@fixture-host", runner=runner).extract_many([url])[url]
    assert result["error"] == "Regional fetch refused unsafe DNS destination"
    assert len(commands) == 1 and "getent" in commands[0][-1]


def test_regional_html_limit_is_explicitly_partial_not_full():
    import subprocess

    def runner(command, **_kwargs):
        if "getent" in command[-1]:
            return subprocess.CompletedProcess(command, 0, stdout=b'198.19.55.29 STREAM cbr.ru\n', stderr=b'')
        html = ('<html><head><title>CBR</title></head><body>' + 'word ' * 30000 + '</body></html>').encode()
        return subprocess.CompletedProcess(command, 0, stdout=html, stderr=b'')

    url = "https://cbr.ru/press/event/?id=32894"
    item = RegionalFetchAdapter(host="fixture@fixture-host", runner=runner).extract_many([url])[url]
    assert item["partial"] is True
    assert item["metadata"]["coverage"] == "regional_visible_text_truncated"
    assert len(item["content"]) == 100000


def test_regional_route_still_works_when_firecrawl_is_unavailable():
    class Regional:
        def extract_many(self, urls):
            return {url: {"url": url, "title": "CBR", "content": "Official page body",
                          "backend_used": "regional-fetch"} for url in urls}

    url = "https://www.cbr.ru/analytics/insideinfo/"
    provider = ResilientExtractProvider(
        primary_backend="firecrawl", regional_fetch_adapter=Regional(),
        regional_fetch_domains=["cbr.ru", "www.cbr.ru"], max_browser_fallbacks_per_call=0,
    )
    result = asyncio.run(provider.extract([url]))[0]
    assert result["backend_used"] == "regional-fetch"
    assert result["attempted_backends"] == ["regional-fetch"]
    assert result["content"] == "Official page body"


def test_free_rescue_handles_only_failed_member_as_explicit_partial(caplog):
    calls = []

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            return [{"url": url, "content": "Complete document" if url.endswith("/ok") else "",
                     **({} if url.endswith("/ok") else {"error": "SCRAPE_ALL_ENGINES_FAILED"})} for url in urls]

    class Local:
        async def extract(self, urls, **_kwargs):
            return [{"url": url, "content": "", "error": "navigation_timeout"} for url in urls]

    class FreeRescue:
        def extract_many(self, urls):
            calls.extend(urls)
            return {url: {"url": url, "title": "Article", "content": "Article begins but the sentence is incomple"}
                    for url in urls}

    urls = ["https://example.org/ok", "https://example.org/blocked"]
    provider = ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        free_rescue_adapter=FreeRescue(), max_keyless_fallbacks_per_call=5,
        max_browser_fallbacks_per_call=0,
    )
    with caplog.at_level(logging.WARNING):
        results = asyncio.run(provider.extract(urls))
    assert calls == urls[1:]
    assert results[0]["content"] == "Complete document"
    assert results[1]["partial"] is True
    assert results[1]["metadata"]["coverage"] == "unverified_fulltext"
    assert results[1]["attempted_backends"] == ["firecrawl", "local-browser", "keyless-free"]
    assert caplog.text.count("Resilient extract fallback outcome=partial") == 1
    assert caplog.text.count("Resilient extract final outcome=partial") == 1
    assert "outcome=failed" not in caplog.text


def test_free_rescue_does_not_retry_local_browser_404():
    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            return [{"url": url, "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"} for url in urls]

    class Local:
        async def extract(self, urls, **_kwargs):
            return [{"url": url, "content": "", "error": "Browser HTTP 404"} for url in urls]

    class Forbidden:
        def extract_many(self, urls):
            raise AssertionError("site-level 404 is terminal")

    url = "https://example.org/missing"
    provider = ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        free_rescue_adapter=Forbidden(), max_keyless_fallbacks_per_call=5,
        max_browser_fallbacks_per_call=0,
    )
    result = asyncio.run(provider.extract([url]))[0]
    assert result["error"] == "Browser HTTP 404"


def test_real_local_backend_runs_two_failed_urls_concurrently_not_serially():
    import threading
    barrier = threading.Barrier(2)
    calls = []

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            return [{"url": url, "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"} for url in urls]

    class Local:
        name = "local-browser"

        def extract(self, urls, **_kwargs):
            assert len(urls) == 1
            calls.extend(urls)
            barrier.wait(timeout=2)
            return [{"url": urls[0], "content": "Recovered article"}]

    urls = ["https://example.org/a", "https://example.org/b"]
    provider = ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        max_browser_fallbacks_per_call=0,
    )
    results = asyncio.run(provider.extract(urls))
    assert set(calls) == set(urls)
    assert [item["content"] for item in results] == ["Recovered article"] * 2


def test_short_or_reordered_backend_batch_cannot_assign_second_page_to_first():
    urls = ["https://example.org/first", "https://example.org/second"]

    class Unreliable:
        async def extract(self, requested, **_kwargs):
            if len(requested) > 1:
                return [{"url": urls[1], "content": "Second page only"}]
            return ([] if requested[0] == urls[0] else
                    [{"url": urls[1], "content": "Second page only"}])

    result = asyncio.run(ResilientExtractProvider(
        primary_provider=Unreliable(), max_browser_fallbacks_per_call=0,
    ).extract(urls))
    assert result[0]["url"] == urls[0] and result[0]["error"]
    assert result[1]["url"] == urls[1] and result[1]["content"] == "Second page only"


@pytest.mark.parametrize("url,kind", [
    ("https://example.org/article", "incomplete_article"),
    ("https://example.org/catalog", "incomplete_catalog"),
])
def test_explicit_backend_incomplete_page_cannot_be_promoted_to_full(url, kind):
    class Incomplete:
        name = "firecrawl"
        async def extract(self, urls, **_kwargs):
            return [{"url": url, "title": "Public listing", "content": "Visible first page text",
                     "metadata": {"coverage": kind}}]

    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Incomplete(), max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["content"] == "Visible first page text"
    assert row["partial"] is True and row["coverage"] == "partial"
    assert row["metadata"]["coverage"] == kind


def test_secondary_partial_page_is_never_logged_as_full_success(caplog):
    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    class Local:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "Excerpt text", "partial": True,
                     "metadata": {"coverage": "incomplete_article"}}]

    with caplog.at_level(logging.WARNING):
        result = asyncio.run(ResilientExtractProvider(
            primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
            max_browser_fallbacks_per_call=0,
        ).extract(["https://example.org/article"]))[0]
    assert result["partial"] is True
    assert caplog.text.count("Resilient extract fallback outcome=partial") == 1
    assert caplog.text.count("Resilient extract final outcome=partial") == 1
    assert "outcome=success" not in caplog.text
    assert "outcome=failed" not in caplog.text


def test_regional_failure_preserves_attempts_when_secondary_domain_recovers(caplog):
    class Regional:
        def extract_many(self, urls):
            return {url: {"url": url, "content": "", "error": "Regional fetch failed (exit 28)"} for url in urls}

    class Forbidden:
        async def extract(self, urls, **_kwargs):
            raise AssertionError("preferred local route must not call Firecrawl")

    class Local:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "CBR official text"}]

    url = "https://cbr.ru/press/event/?id=32894"
    with caplog.at_level(logging.WARNING):
        result = asyncio.run(ResilientExtractProvider(
            primary_provider=Forbidden(), secondary_provider=Local(), secondary_backend="local-browser",
            prefer_secondary_domains=["cbr.ru"], regional_fetch_adapter=Regional(),
            regional_fetch_domains=["cbr.ru"], max_browser_fallbacks_per_call=0,
        ).extract([url]))[0]
    assert result["attempted_backends"] == ["regional-fetch", "local-browser"]
    assert result["metadata"]["previous_error"] == "Regional fetch failed (exit 28)"
    assert "outcome=success primary=regional-fetch fallback=local-browser" in caplog.text


def test_local_empty_content_goes_to_real_free_adapter_as_partial(monkeypatch):
    calls = []

    def free_ring(name, urls):
        calls.append((name, list(urls)))
        return [{"url": urls[0], "title": "Recovered excerpt", "content": "Publisher excerpt"}]

    plugins = types.ModuleType("plugins")
    plugins.__path__ = []
    web = types.ModuleType("plugins.web")
    web.__path__ = []
    ring = types.ModuleType("plugins.web.keyless_mcp")
    setattr(ring, "_ring_order", lambda _name: ["exa"])
    setattr(ring, "_KEYLESS_EXTRACTORS", {"exa": lambda urls: free_ring("resilient-extract", urls)})
    setattr(ring, "_is_rate_limitish", lambda error: "429" in error)
    monkeypatch.setitem(sys.modules, "plugins", plugins)
    monkeypatch.setitem(sys.modules, "plugins.web", web)
    monkeypatch.setitem(sys.modules, "plugins.web.keyless_mcp", ring)

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    class Local:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "", "error": "Local browser returned empty content"}]

    url = "https://example.org/empty"
    result = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        free_rescue_adapter=FreeRescueAdapter(), max_keyless_fallbacks_per_call=1,
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert calls == [("resilient-extract", [url])]
    assert result["partial"] is True and result["backend_used"] == "keyless-exa"
    assert result["metadata"]["coverage"] == "unverified_fulltext"


def test_unconfigured_brightdata_backend_cannot_run_even_with_injected_provider():
    calls = []

    class Forbidden:
        async def extract(self, urls, **_kwargs):
            calls.extend(urls)
            raise AssertionError("no paid provider call without explicit backend name")

    class Primary:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    url = "https://www.ozon.ru/product/example-123/"
    result = asyncio.run(ResilientExtractProvider(
        primary_provider=Primary(), secondary_backend="local-browser",
        tertiary_provider=Forbidden(), tertiary_backend="",
        prefer_tertiary_domains=["ozon.ru"], max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert result["error"]
    assert "brightdata-unlocker" not in result["attempted_backends"]
    assert calls == []


def test_free_rescue_preserves_serving_vendor_after_bounded_rate_limit_failover(monkeypatch):
    calls = []
    plugins = types.ModuleType("plugins")
    plugins.__path__ = []
    web = types.ModuleType("plugins.web")
    web.__path__ = []
    ring = types.ModuleType("plugins.web.keyless_mcp")
    setattr(ring, "_ring_order", lambda _name: ["parallel", "exa", "keenable"])

    def reply(vendor, url):
        calls.append(vendor)
        return [{"url": url, "title": "Source", "content": "Article excerpt"}] if vendor == "exa" else [
            {"url": url, "error": "429 rate limit", "content": ""}]

    setattr(ring, "_KEYLESS_EXTRACTORS", {
        name: (lambda urls, vendor=name: reply(vendor, urls[0]))
        for name in ("parallel", "exa", "keenable")
    })
    setattr(ring, "_is_rate_limitish", lambda error: "429" in error)
    monkeypatch.setitem(sys.modules, "plugins", plugins)
    monkeypatch.setitem(sys.modules, "plugins.web", web)
    monkeypatch.setitem(sys.modules, "plugins.web.keyless_mcp", ring)

    url = "https://example.org/article"
    item = FreeRescueAdapter().extract_many([url])[url]
    assert calls == ["parallel", "exa"]
    assert item["backend_used"] == "keyless-exa"
    assert item["metadata"]["vendor"] == "exa"


def test_configured_brightdata_has_no_monthly_url_cap():
    calls = []
    fast_modes = []

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    class Local:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "", "error": "navigation_timeout"}]

    class Unlocker:
        name = "brightdata-unlocker"

        async def extract(self, urls, **_kwargs):
            calls.extend(urls)
            fast_modes.append(_kwargs.get("fast_mode"))
            return [{"url": urls[0], "content": "Recovered product card"}]

    urls = ["https://www.ozon.ru/product/a/", "https://www.ozon.ru/product/b/"]
    provider = ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        tertiary_provider=Unlocker(), tertiary_backend="brightdata-unlocker",
        brightdata_balance_checker=lambda: True,
        max_browser_fallbacks_per_call=0,
    )
    results = asyncio.run(provider.extract(urls))
    assert calls == urls and fast_modes == [True, True]
    assert all(r.get("backend_used") == "brightdata-unlocker" and not r.get("error") for r in results)


def test_one_hung_url_cannot_erase_another_success_in_same_batch():
    class Primary:
        async def extract(self, urls, **_kwargs):
            if urls[0].endswith("/hung"):
                await asyncio.Event().wait()
            return [{"url": urls[0], "content": "Verified page body"}]

    urls = ["https://example.org/ok", "https://example.org/hung"]
    provider = ResilientExtractProvider(
        primary_provider=Primary(), per_url_timeout_seconds=0.05,
        max_browser_fallbacks_per_call=0,
    )
    results = asyncio.run(asyncio.wait_for(provider.extract(urls), timeout=1))
    assert results[0]["content"] == "Verified page body"
    assert results[1]["url"] == urls[1]
    assert "timeout" in results[1]["error"].lower()


def test_brightdata_stage_timeout_is_bounded_before_outer_url_deadline():
    class Primary:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    class Unlocker:
        name = "brightdata-unlocker"

        async def extract(self, urls, **_kwargs):
            await asyncio.Event().wait()

    url = "https://example.org/blocked"
    provider = ResilientExtractProvider(
        primary_provider=Primary(), tertiary_provider=Unlocker(), tertiary_backend="brightdata-unlocker",
        brightdata_balance_checker=lambda: True,
        brightdata_stage_timeout_seconds=0.05, per_url_timeout_seconds=1,
        max_browser_fallbacks_per_call=0,
    )
    result = asyncio.run(asyncio.wait_for(provider.extract([url]), timeout=0.5))[0]
    assert "stage timeout" in result["error"].lower()


def test_free_rescue_budget_applies_to_whole_mixed_batch():
    calls = []

    class Primary:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    class Free:
        def extract_many(self, urls):
            calls.extend(urls)
            return {urls[0]: {"url": urls[0], "content": "Some body text"}}

    urls = ["https://example.org/a", "https://example.org/b", "https://example.org/c"]
    results = asyncio.run(ResilientExtractProvider(
        primary_provider=Primary(), free_rescue_adapter=Free(),
        max_keyless_fallbacks_per_call=1, max_browser_fallbacks_per_call=0,
    ).extract(urls))
    assert len(calls) == 1
    assert sum(bool(r.get("partial")) for r in results) == 1
    assert sum(bool(r.get("error")) for r in results) == 2


def test_brightdata_refuses_call_when_account_reports_billable_costs():
    calls = []

    class Unlocker:
        name = "brightdata-unlocker"

        async def extract(self, urls, **_kwargs):
            calls.extend(urls)
            return [{"url": urls[0], "content": "should not happen"}]

    class Primary:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "", "error": "SCRAPE_ALL_ENGINES_FAILED"}]

    url = "https://example.org/protected"
    provider = ResilientExtractProvider(
        primary_provider=Primary(), tertiary_provider=Unlocker(), tertiary_backend="brightdata-unlocker",
        brightdata_balance_checker=lambda: False,
        max_browser_fallbacks_per_call=0,
    )
    result = asyncio.run(provider.extract([url]))[0]
    assert calls == []
    assert "BRD_BILLING_GUARD" in result["error"]


def test_auth_required_ozon_uses_signed_in_route_only():
    calls = []
    class Regional:
        def extract_many(self, urls):
            calls.append("authenticated-ozon")
            return {u: {"url": u, "title": "GMKtec", "content": "Signed-in product",
                        "backend_used": "regional-browser", "metadata": {"authenticated": True,
                        "sourceURL": u, "route": "kz-auth-ozon-cdp"}} for u in urls}
    class Public:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            calls.append("public")
            return [{"url": urls[0], "content": "anonymous"}]
    url = "https://www.ozon.ru/product/sku-2732119014/"
    row = asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        regional_browser_host="local", regional_browser_adapter=Regional(),
        authenticated_extract_domains=["ozon.ru"]).extract([url]))[0]
    assert calls == ["authenticated-ozon"]
    assert row["content"] == "Signed-in product"
    assert row["attempted_backends"] == ["regional-browser"]
    assert row["metadata"]["authenticated"] is True


@pytest.mark.parametrize('status', [404, 410])
def test_authenticated_only_missing_document_is_not_a_login_ticket(tmp_path, status):
    from human_action import HumanActionOutbox
    local_error = f'Browser HTTP {status}'
    url = 'https://docs.cloud.google.com/billing/docs/how-to/manage-access-billing'
    outbox = HumanActionOutbox(tmp_path/'outbox.sqlite', tmp_path/'kanban.db')
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            return [{'url': urls[0], 'title': '', 'content': '',
                     'error': local_error, 'backend_used': self.name}]
    class Forbidden:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            raise AssertionError('Missing authenticated URL must not become a public fallback')
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Forbidden(), secondary_provider=Local(),
        secondary_backend='local-browser',
        authenticated_extract_domains=['docs.cloud.google.com'],
        human_action_notifier=outbox.enqueue).extract([url]))[0]
    assert row['error'] == local_error
    assert row.get('human_action') is None
    assert row['attempted_backends'] == ['local-browser']
    assert not outbox.has_active_ticket(url, 'auth_unavailable')


@pytest.mark.parametrize('host', ['docs.cloud.google.com', 'cloud.google.com'])
def test_public_google_cloud_document_does_not_create_account_ticket(tmp_path, host):
    from human_action import HumanActionOutbox
    url = f'https://{host}/billing/docs/how-to/grant-access-to-billing'
    outbox = HumanActionOutbox(tmp_path / 'outbox.sqlite', tmp_path / 'kanban.db')
    calls = []

    class Public:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            calls.append('public')
            return [{'url': urls[0], 'content': 'Public billing documentation',
                     'metadata': {'sourceURL': urls[0]}}]

    class Browser:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append('browser')
            return [{'url': urls[0], 'content': 'Public billing documentation',
                     'backend_used': self.name, 'metadata': {'sourceURL': urls[0]}}]

    provider = ResilientExtractProvider(
        primary_provider=Public(), secondary_provider=Browser(),
        secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'],
        human_action_notifier=outbox.enqueue)
    result = asyncio.run(provider.extract([url]))[0]
    assert result['content'] == 'Public billing documentation'
    assert calls == ['browser']
    assert not outbox.has_active_ticket(url, 'auth_unavailable')


def test_public_google_cloud_document_rejects_account_redirect(tmp_path):
    url = 'https://docs.cloud.google.com/billing/docs/how-to/grant-access-to-billing'

    class Public:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            return [{'url': urls[0], 'content': 'PRIVATE ACCOUNT TEXT',
                     'metadata': {'sourceURL': 'https://accounts.google.com/signin'}}]

    provider = ResilientExtractProvider(
        primary_provider=Public(), authenticated_extract_domains=['google.com'])
    result = asyncio.run(provider.extract([url]))[0]
    assert result['content'] == ''
    assert result.get('blocked_by_policy') is True


def test_public_cloud_document_uses_browser_chunks_without_account_ticket(tmp_path):
    from human_action import HumanActionOutbox
    url = 'https://docs.cloud.google.com/billing/docs/how-to/grant-access-to-billing'
    next_url = url + '#hermes-extract-offset=12000'
    outbox = HumanActionOutbox(tmp_path / 'outbox.sqlite', tmp_path / 'kanban.db')
    calls = []

    class Public:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            calls.append(('public', urls[0]))
            raise AssertionError('Healthy browser should serve the public documentation')

    class Browser:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append(('browser', urls[0]))
            return [{'url': urls[0], 'content': 'Document body ' +
                     (f'next chunk: {next_url}' if urls[0] == url else 'end section'),
                     'coverage': 'partial', 'partial': True, 'backend_used': self.name,
                     'metadata': {'sourceURL': url}}]

    provider = ResilientExtractProvider(
        primary_provider=Public(), secondary_provider=Browser(),
        secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'],
        human_action_notifier=outbox.enqueue)
    first = asyncio.run(provider.extract([url]))[0]
    second = asyncio.run(provider.extract([next_url]))[0]
    assert next_url in first['content']
    assert 'end section' in second['content']
    assert calls == [('browser', url), ('browser', next_url)]
    assert not outbox.has_active_ticket(url, 'auth_unavailable')


def test_public_cloud_docs_exception_requires_canonical_https():
    provider = ResilientExtractProvider(authenticated_extract_domains=['google.com'])
    assert provider._requires_auth('https://docs.cloud.google.com/guide') is False
    assert provider._requires_auth('http://docs.cloud.google.com/guide') is True
    assert provider._requires_auth('https://user@docs.cloud.google.com/guide') is True
    assert provider._requires_auth('https://docs.cloud.google.com:8443/guide') is True


def test_public_cloud_document_browser_failure_uses_firecrawl_without_ticket(tmp_path):
    from human_action import HumanActionOutbox
    url = 'https://docs.cloud.google.com/billing/docs/how-to/grant-access-to-billing'
    outbox = HumanActionOutbox(tmp_path / 'outbox.sqlite', tmp_path / 'kanban.db')
    calls = []

    class Browser:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append('browser')
            return [{'url': urls[0], 'content': '', 'backend_used': self.name,
                     'error': 'Local browser extract failed: cdp_unavailable',
                     'error_code': 'cdp_unavailable'}]

    class Public:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            calls.append('public')
            return [{'url': urls[0], 'content': 'Public billing documentation',
                     'metadata': {'sourceURL': urls[0]}}]

    provider = ResilientExtractProvider(
        primary_provider=Public(), secondary_provider=Browser(),
        secondary_backend='local-browser', authenticated_extract_domains=['google.com'],
        human_action_notifier=outbox.enqueue)
    result = asyncio.run(provider.extract([url]))[0]
    assert result['content'] == 'Public billing documentation'
    assert calls[-1] == 'public'
    assert not outbox.has_active_ticket(url, 'auth_unavailable')


def test_auth_failed_public_fallback_never_reuses_logged_in_browser(tmp_path):
    from human_action import HumanActionOutbox
    calls = []
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append('local-browser')
            if calls.count('local-browser') == 1:
                return [{'url': urls[0], 'content': '', 'error': 'auth_unverified'}]
            return [{'url': urls[0], 'content': 'ACCOUNT SECRET',
                     'metadata': {'authenticated': True}}]
    class Public:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            calls.append('firecrawl')
            return [{'url': urls[0], 'content': 'PUBLIC PAGE'}]
    url='https://www.google.com/page'
    outbox=HumanActionOutbox(tmp_path/'outbox.sqlite',tmp_path/'kanban.db')
    row=asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        secondary_provider=Local(),secondary_backend='local-browser',
        prefer_secondary_domains=['google.com'],authenticated_extract_domains=['google.com'],
        human_action_notifier=outbox.enqueue).extract([url]))[0]
    assert calls == ['local-browser', 'firecrawl']
    assert row['content'] == 'PUBLIC PAGE'
    assert row['metadata']['authenticated'] is False
    assert outbox.has_active_ticket(url,'auth_unavailable')


def test_auth_public_fallback_rejects_provider_claim_of_account_content(tmp_path):
    from human_action import HumanActionOutbox
    url = 'https://www.google.com/page'
    outbox = HumanActionOutbox(tmp_path/'outbox.sqlite',tmp_path/'kanban.db')
    class Local:
        name='local-browser'
        async def extract(self, urls, **kwargs):
            return [{'url':urls[0],'content':'','error':'auth_unverified'}]
    class Public:
        name='firecrawl'
        async def extract(self, urls, **kwargs):
            return [{'url':urls[0],'content':'ACCOUNT SECRET',
                     'authenticated':True}]
    row=asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        secondary_provider=Local(), secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'],
        human_action_notifier=outbox.enqueue).extract([url]))[0]
    assert row['error'] and row['content']==''
    assert row.get('fallback_reason') != 'authenticated_session_failed_anonymous_fallback'
    assert outbox.has_active_ticket(url,'auth_unavailable')


def test_auth_required_notifier_false_without_ticket_fails_closed():
    class Notifier:
        def __call__(self, url, kind):
            return False  # rejected URL or failed durable enqueue
    calls = []
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append('local-browser')
            return [{'url': urls[0], 'content': '', 'error': 'auth_unverified'}]
    class Public:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            calls.append('firecrawl')
            return [{'url': urls[0], 'content': 'anonymous'}]
    url = 'https://www.google.com/page'
    row = asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        secondary_provider=Local(), secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'],
        human_action_notifier=Notifier()).extract([url]))[0]
    assert calls == ['local-browser']
    assert row['error'] and row['content'] == ''


def test_auth_required_existing_durable_ticket_allows_anonymous_fallback(tmp_path):
    from human_action import HumanActionOutbox
    url = 'https://www.google.com/page?opaque=never-stored'
    outbox = HumanActionOutbox(tmp_path/'outbox.sqlite', tmp_path/'kanban.db')
    assert outbox.enqueue(url, 'auth_unavailable') is True
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            return [{'url': urls[0], 'content': '', 'error': 'auth_unverified'}]
    class Public:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            return [{'url': urls[0], 'content': 'public page'}]
    row = asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        secondary_provider=Local(), secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'],
        human_action_notifier=outbox.enqueue).extract([url]))[0]
    assert row['content'] == 'public page'
    assert row['fallback_reason'] == 'authenticated_session_failed_anonymous_fallback'
    assert outbox.has_active_ticket(url, 'auth_unavailable')
    assert outbox.due() == []  # transport diagnostics are durable, not human-action tickets
    assert b'opaque=never-stored' not in outbox.path.read_bytes()


def test_auth_required_ozon_failure_tickets_then_marks_anonymous_fallback(tmp_path):
    from human_action import HumanActionOutbox
    calls = []
    outbox = HumanActionOutbox(tmp_path/'outbox.sqlite',tmp_path/'kanban.db')
    class Regional:
        def extract_many(self, urls):
            calls.append("authenticated-ozon")
            return {u: {"url": u, "title": "", "content": "",
                        "error": "login_required", "human_action": "login_required"} for u in urls}
    class Public:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            calls.append("public")
            return [{"url": urls[0], "content": "anonymous"}]
    url = "https://www.ozon.ru/product/sku-2732119014/"
    row = asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        regional_browser_host="local", regional_browser_adapter=Regional(),
        authenticated_extract_domains=["ozon.ru"],
        human_action_notifier=outbox.enqueue).extract([url]))[0]
    assert calls == ["authenticated-ozon", "public"]
    assert outbox.has_active_ticket(url, "login_required")
    assert row["content"] == "anonymous" and not row.get("error")
    assert row["metadata"]["authenticated"] is False
    assert row["fallback_reason"] == "authenticated_session_failed_anonymous_fallback"
    assert row["attempted_backends"] == ["regional-browser", "firecrawl"]


def test_public_live_url_retries_transient_local_worker_before_tertiary():
    url = 'https://example.org/live-article'
    calls = []
    class Firecrawl:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            calls.append('firecrawl')
            return [{'url': url, 'content': '', 'error': 'SCRAPE_ALL_ENGINES_FAILED'}]
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append('local-browser')
            if calls.count('local-browser') == 1:
                return [{'url': url, 'content': '', 'error': 'worker failed', 'error_code': 'worker_error'}]
            return [{'url': url, 'title': 'Article', 'content': 'The browser-visible article body',
                     'coverage': 'unverified'}]
    class Forbidden:
        name = 'brightdata-unlocker'
        async def extract(self, *args, **kwargs): raise AssertionError('paid route called')
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend='local-browser',
        tertiary_provider=Forbidden(), tertiary_backend='brightdata-unlocker',
    ).extract([url]))[0]
    assert calls == ['firecrawl', 'local-browser', 'local-browser']
    assert not row.get('error')
    assert row['content'] == 'The browser-visible article body'
    assert row['attempted_backends'] == ['firecrawl', 'local-browser', 'local-browser']


def test_google_transient_worker_failure_retries_attested_browser_without_ticket_or_public_route(tmp_path):
    from human_action import HumanActionOutbox
    calls = []
    url = 'https://www.google.com/search?q=example'
    outbox = HumanActionOutbox(tmp_path/'outbox.sqlite', tmp_path/'kanban.db')
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append(('local-browser', urls[0]))
            if len(calls) == 1:
                return [{'url': url, 'content': '', 'error': 'worker failed',
                         'error_code': 'worker_error'}]
            return [{'url': url, 'content': 'Signed-in result',
                     'metadata': {'authenticated': True, 'sourceURL': url}}]
    class Forbidden:
        name = 'firecrawl'
        async def extract(self, *args, **kwargs): raise AssertionError('public route called')
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Forbidden(), secondary_provider=Local(), secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'], human_action_notifier=outbox.enqueue,
    ).extract([url]))[0]
    assert calls == [('local-browser', url), ('local-browser', url)]
    assert row['content'] == 'Signed-in result'
    assert row['attempted_backends'] == ['local-browser', 'local-browser']
    assert outbox.due() == []


def test_google_repeated_worker_error_fails_without_ticket_or_anonymous_fetch(tmp_path):
    from human_action import HumanActionOutbox
    url = 'https://news.google.com/rss/articles/opaque?oc=5'
    outbox = HumanActionOutbox(tmp_path/'outbox.sqlite', tmp_path/'kanban.db')
    calls = []
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append(urls[0])
            return [{'url': url, 'content': '', 'error': 'worker failed',
                     'error_code': 'worker_error'}]
    class Forbidden:
        name = 'firecrawl'
        async def extract(self, *args, **kwargs): raise AssertionError('public route called')
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Forbidden(), secondary_provider=Local(), secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'], human_action_notifier=outbox.enqueue,
    ).extract([url]))[0]
    assert calls == [url, url]
    assert row['error'] and row['content'] == ''
    assert row['attempted_backends'] == ['local-browser', 'local-browser']
    assert outbox.due() == []


def test_google_news_empty_shell_then_redirect_recovers_public_article():
    news = 'https://news.google.com/rss/articles/opaque?oc=5'
    publisher = 'https://example.org/story'
    calls = []
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append(('local-browser', urls[0]))
            if len(calls) == 1:
                return [{'url': news, 'error': 'redirect unresolved', 'content': '',
                         'error_code': 'news_unresolved'}]
            return [{'url': news, 'error': 'publisher URL resolved', 'content': '',
                     'error_code': 'publisher_handoff', 'resolved_url': publisher}]
    class Firecrawl:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            calls.append(('firecrawl', urls[0]))
            return [{'url': publisher, 'title': 'Story', 'content': 'Public article body'}]
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'],
    ).extract([news]))[0]
    assert calls == [('local-browser', news), ('local-browser', news), ('firecrawl', publisher)]
    assert 'Public article body' in row['content']
    assert row['attempted_backends'] == ['local-browser', 'local-browser', 'firecrawl']


def test_google_news_handoff_fetches_public_publisher_without_anon_google_or_paid_route():
    calls = []
    news = 'https://news.google.com/rss/articles/opaque?oc=5'
    publisher = 'https://example.org/story'
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append(('local-browser', urls[0]))
            assert urls[0] == news
            return [{'url': news, 'content': '', 'error': 'publisher URL resolved',
                     'error_code': 'publisher_handoff', 'resolved_url': publisher}]
    class Firecrawl:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            calls.append(('firecrawl', urls[0]))
            assert urls[0] == publisher
            return [{'url': publisher, 'title': 'Verified story', 'content': 'Real public publisher article'}]
    class Forbidden:
        name = 'brightdata-unlocker'
        async def extract(self, *args, **kwargs): raise AssertionError('paid route called')
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend='local-browser',
        tertiary_provider=Forbidden(), tertiary_backend='brightdata-unlocker',
        authenticated_extract_domains=['google.com'],
    ).extract([news]))[0]
    assert calls == [('local-browser', news), ('firecrawl', publisher)]
    assert row['url'] == news and row['title'] == 'Verified story'
    assert publisher in row['content'] and 'Real public publisher article' in row['content']
    assert row['metadata']['sourceURL'] == news and row['metadata']['finalURL'] == publisher
    assert row['attempted_backends'] == ['local-browser', 'firecrawl']
    assert row['fallback_reason'] == 'google_news_publisher_handoff'


def test_google_news_handoff_uses_persistent_browser_if_public_firecrawl_fails():
    calls = []
    news = 'https://news.google.com/rss/articles/opaque?oc=5'
    publisher = 'https://example.org/story'
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append(('local-browser', urls[0]))
            if urls[0] == news:
                return [{'url': news, 'error_code': 'publisher_handoff', 'resolved_url': publisher,
                         'error': 'publisher URL resolved', 'content': ''}]
            return [{'url': publisher, 'title': 'Story', 'content': 'Readable article body',
                     'coverage': 'unverified'}]
    class Firecrawl:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            calls.append(('firecrawl', urls[0]))
            assert urls[0] == publisher
            return [{'url': publisher, 'error': 'timed out', 'content': ''}]
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'],
    ).extract([news]))[0]
    assert calls == [('local-browser', news), ('firecrawl', publisher), ('local-browser', publisher)]
    assert 'Readable article body' in row['content'] and row['partial'] is True
    assert row['attempted_backends'] == ['local-browser', 'firecrawl', 'local-browser']


def test_google_news_handoff_rejects_unverified_publisher_url_without_fetch():
    news = 'https://news.google.com/rss/articles/opaque?oc=5'
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            return [{'url': news, 'error': 'publisher URL resolved', 'content': '',
                     'error_code': 'publisher_handoff', 'resolved_url': 'https://127.0.0.1/private'}]
    class Forbidden:
        name = 'firecrawl'
        async def extract(self, *args, **kwargs): raise AssertionError('unsafe destination fetched')
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Forbidden(), secondary_provider=Local(), secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'],
    ).extract([news]))[0]
    assert row['error'] and row['content'] == ''
    assert row['attempted_backends'] == ['local-browser']


def test_google_news_publisher_redirect_back_to_protected_origin_drops_body():
    news = 'https://news.google.com/rss/articles/opaque?oc=5'
    publisher = 'https://example.org/story'
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            if urls[0] == news:
                return [{'url': news, 'error_code': 'publisher_handoff',
                         'resolved_url': publisher, 'error': 'URL only', 'content': ''}]
            return [{'url': publisher, 'content': 'ACCOUNT SECRET',
                     'metadata': {'sourceURL': publisher, 'finalURL': 'https://mail.google.com/private'}}]
    class Firecrawl:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            return [{'url': publisher, 'content': 'ACCOUNT SECRET',
                     'metadata': {'sourceURL': publisher, 'finalURL': 'https://mail.google.com/private'}}]
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'],
    ).extract([news]))[0]
    assert row['error'] and row['content'] == ''
    assert 'ACCOUNT SECRET' not in str(row)


def test_auth_required_google_uses_attested_local_browser_only():
    calls = []
    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            calls.append("local-browser")
            return [{"url": urls[0], "title": "Google", "content": "Account content",
                     "metadata": {"authenticated": True, "sourceURL": urls[0]}}]
    class Public:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            calls.append("firecrawl")
            return [{"url": urls[0], "content": "anonymous"}]
    url = "https://www.google.com/example"
    row = asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        secondary_provider=Local(), secondary_backend="local-browser",
        authenticated_extract_domains=["google.com"]).extract([url]))[0]
    assert calls == ["local-browser"]
    assert row["content"] == "Account content"
    assert row["attempted_backends"] == ["local-browser"]


def test_auth_required_local_unattested_page_is_not_public_fallback(tmp_path):
    from human_action import HumanActionOutbox
    calls = []
    outbox = HumanActionOutbox(tmp_path/'outbox.sqlite',tmp_path/'kanban.db')
    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            calls.append("local-browser")
            return [{"url": urls[0], "title": "Yandex Market", "content": "Unauthenticated price"}]
    class Public:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            calls.append("firecrawl")
            return [{"url": urls[0], "content": "anonymous"}]
    url = "https://market.yandex.ru/card/123"
    row = asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        secondary_provider=Local(), secondary_backend="local-browser",
        authenticated_extract_domains=["market.yandex.ru"],
        human_action_notifier=outbox.enqueue).extract([url]))[0]
    assert calls == ["local-browser", "firecrawl"]
    assert outbox.has_active_ticket(url, "auth_unavailable")
    assert row["content"] == "anonymous" and not row.get("error")
    assert row["metadata"]["authenticated"] is False
    assert row["fallback_reason"] == "authenticated_session_failed_anonymous_fallback"


def test_auth_required_does_not_anonymize_without_ticket_enqueue():
    calls = []
    class Local:
        name = "local-browser"
        async def extract(self, urls, **kwargs):
            calls.append("local-browser")
            return [{"url": urls[0], "content": "", "error": "login_required",
                     "human_action": "login_required"}]
    class Public:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            calls.append("firecrawl")
            return [{"url": urls[0], "content": "anonymous"}]
    def broken_notifier(*_args):
        raise OSError("outbox unavailable")
    row = asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        secondary_provider=Local(), secondary_backend="local-browser",
        authenticated_extract_domains=["google.com"],
        human_action_notifier=broken_notifier).extract(["https://www.google.com/example"]))[0]
    assert calls == ["local-browser"]
    assert row["error"] and row["content"] == ""


def test_protected_url_with_userinfo_never_reaches_any_backend(tmp_path):
    from human_action import HumanActionOutbox
    calls = []
    class Provider:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            calls.append(urls[0])
            return [{'url': urls[0], 'content': 'anonymous'}]
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append(urls[0])
            return [{'url': urls[0], 'content': '', 'error': 'login_required'}]
    url = 'https://user:pass@www.google.com/page'
    outbox = HumanActionOutbox(tmp_path/'outbox.sqlite', tmp_path/'kanban.db')
    row = asyncio.run(ResilientExtractProvider(primary_provider=Provider(),
        secondary_provider=Local(), secondary_backend='local-browser',
        authenticated_extract_domains=['google.com'],
        human_action_notifier=outbox.enqueue).extract([url]))[0]
    assert calls == []
    assert row['error'] and row['content'] == ''
    assert outbox.due() == []


@pytest.mark.parametrize('url', [
    'https://www.google.com./page',
    'https://www.ozon.ru./product/sku-2732119014/',
    'https://www.google%2Ecom/page',
    'https://www.google%EF%BC%8Ecom/page',
    'https://www.ozon%E3%80%82ru/product/sku-2732119014/',
])
def test_noncanonical_protected_host_cannot_bypass_auth_first(url):
    calls = []
    class Public:
        name = 'firecrawl'
        async def extract(self, urls, **kwargs):
            calls.append('firecrawl')
            return [{'url': urls[0], 'content': 'anonymous'}]
    class Local:
        name = 'local-browser'
        async def extract(self, urls, **kwargs):
            calls.append('local-browser')
            return [{'url': urls[0], 'content': '', 'error': 'auth_unverified'}]
    row = asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        secondary_provider=Local(), secondary_backend='local-browser',
        authenticated_extract_domains=['google.com','ozon.ru']).extract([url]))[0]
    assert calls == []
    assert row['error'] and row['content'] == ''


def test_http_protected_origin_does_not_use_public_backend():
    calls = []
    class Public:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            calls.append("firecrawl")
            return [{"url": urls[0], "content": "insecure anonymous"}]
    row = asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        authenticated_extract_domains=["google.com"]).extract(["http://www.google.com/page"]))[0]
    assert calls == []
    assert row["error"] and row["content"] == ""


def test_auth_domain_suffix_does_not_match_lookalike():
    calls = []
    class Public:
        name = "firecrawl"
        async def extract(self, urls, **kwargs):
            calls.append("firecrawl")
            return [{"url": urls[0], "content": "public data"}]
    url = "https://www.google.com.evil.test/page"
    row = asyncio.run(ResilientExtractProvider(primary_provider=Public(),
        authenticated_extract_domains=["google.com"]).extract([url]))[0]
    assert calls == ["firecrawl"] and row["content"] == "public data"


def test_marketplace_public_page_with_sign_in_nav_stays_usable_without_ticket():
    calls, tickets = [], []

    class Local:
        name = "local-browser"

        async def extract(self, urls, **_kwargs):
            calls.append("local-browser")
            return [{"url": urls[0], "title": "Product page",
                     "content": "Яндекс\nКаталог\nВойти\nМини ПК\nЦена 80 000 ₽\n" + "Product details " * 100}]

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            calls.append("firecrawl")
            return [{"url": urls[0], "title": "Product page", "content": "Public offer details"}]

    url = "https://market.yandex.ru/card/product-123"
    result = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        prefer_secondary_domains=["market.yandex.ru"],
        human_action_notifier=lambda page, kind: tickets.append((page, kind)),
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert calls == ["local-browser"]
    assert tickets == []
    assert result["backend_used"] == "local-browser"
    assert result["attempted_backends"] == calls


def test_challenge_ticket_does_not_stop_backend_fallback():
    calls, tickets = [], []

    class Local:
        name = "local-browser"

        async def extract(self, urls, **_kwargs):
            calls.append("local-browser")
            return [{"url": urls[0], "error": "Local browser received challenge page", "content": "",
                     "human_action": "captcha"}]

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            calls.append("firecrawl")
            return [{"url": urls[0], "content": "Recovered page body"}]

    url = "https://www.ozon.ru/product/sku-123"
    result = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        prefer_secondary_domains=["ozon.ru"],
        human_action_notifier=lambda page, kind: tickets.append((page, kind)),
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert calls == ["local-browser", "firecrawl"]
    assert tickets == [(url, "captcha")]
    assert result["content"] == "Recovered page body"


@pytest.mark.parametrize("kind", ["login_required", "verification_required"])
def test_typed_local_auth_intervention_creates_ticket_then_falls_back(kind):
    calls, tickets = [], []

    class Local:
        name = "local-browser"

        async def extract(self, urls, **_kwargs):
            calls.append("local-browser")
            return [{"url": urls[0], "error": "Browser login or verification shell", "content": "",
                     "human_action": kind}]

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            calls.append("firecrawl")
            return [{"url": urls[0], "content": "Public fallback page body"}]

    url = "https://www.avito.ru/moskva/kompyutery/123456"
    result = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        prefer_secondary_domains=["avito.ru"],
        human_action_notifier=lambda page, kind: tickets.append((page, kind)),
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert tickets == [(url, kind)]
    assert calls == ["local-browser", "firecrawl"]
    assert result["backend_used"] == "firecrawl"


def test_ticket_enqueue_failure_does_not_block_backend_fallback():
    class Local:
        name = "local-browser"

        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "error": "Browser challenge page", "content": "",
                     "human_action": "captcha"}]

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "Publisher text"}]

    def broken_notifier(_url, _kind):
        raise OSError("unavailable")

    result = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        prefer_secondary_domains=["ozon.ru"], human_action_notifier=broken_notifier,
        max_browser_fallbacks_per_call=0,
    ).extract(["https://www.ozon.ru/product/123"]))[0]
    assert result["backend_used"] == "firecrawl"
    assert result["content"] == "Publisher text"


def test_local_challenge_enqueues_durable_ticket_without_blocking_fallback(tmp_path, monkeypatch):
    constants = types.ModuleType("hermes_constants")
    constants.get_hermes_home = lambda: tmp_path
    monkeypatch.setitem(sys.modules, "hermes_constants", constants)

    class Local:
        name = "local-browser"

        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "error": "Browser challenge page", "content": "",
                     "human_action": "captcha"}]

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "Fallback content"}]

    url = "https://www.ozon.ru/product/sku-123?secret=NEVER_STORE"
    provider = ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        prefer_secondary_domains=["ozon.ru"],
        human_action_target="matrix:!room:server:$thread",
        human_action_novnc_url="https://browser.example/vnc.html",
        max_browser_fallbacks_per_call=0,
    )
    result = asyncio.run(provider.extract([url]))[0]
    assert result["backend_used"] == "firecrawl"
    from human_action import HumanActionOutbox
    rows = HumanActionOutbox(tmp_path / "state/web-human-action-outbox.sqlite", tmp_path / "kanban.db").due()
    assert len(rows) == 1 and rows[0]["kind"] == "captcha"
    assert rows[0]["url"] == "https://www.ozon.ru/"


def test_transient_local_browser_failure_does_not_open_human_ticket():
    tickets = []

    class Local:
        name = "local-browser"

        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "error": "navigation_timeout", "content": ""}]

    class Firecrawl:
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "content": "Recovered body"}]

    result = asyncio.run(ResilientExtractProvider(
        primary_provider=Firecrawl(), secondary_provider=Local(), secondary_backend="local-browser",
        prefer_secondary_domains=["ozon.ru"],
        human_action_notifier=lambda page, kind: tickets.append((page, kind)),
        max_browser_fallbacks_per_call=0,
    ).extract(["https://www.ozon.ru/product/sku-123"]))[0]
    assert tickets == []
    assert result["backend_used"] == "firecrawl"


def test_reddit_zero_comments_without_authenticated_census_is_not_full():
    url = "https://reddit.com/r/programming/comments/abc123/story/"
    class Local:
        name = "local-browser"
        async def extract(self, urls, **_kwargs):
            return [{"url": url, "title": "Thread", "content": "0 Comments\nComments Section",
                     "reddit_reply_count": 0, "reddit_comment_count": 0}]
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=StubPrimary(), secondary_provider=Local(), secondary_backend="local-browser",
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["coverage"] != "full"


@pytest.mark.parametrize("host", ["reddit.com", "www.reddit.com"])
@pytest.mark.parametrize("prefer", [[], ["reddit.com"]])
def test_reddit_html_always_uses_only_local_browser(host, prefer):
    calls = []
    class Backend:
        def __init__(self, name):
            self.name = name
        async def extract(self, urls, **_kwargs):
            calls.append(self.name)
            if self.name != "local-browser":
                raise AssertionError("Reddit must not reach third-party extraction")
            return [{"url": urls[0], "title": "Thread", "content": "0 Comments\nComments Section",
                     "reddit_reply_count": 0, "reddit_comment_count": 0,
                     "reddit_ui_certified": True, "reddit_ui_comment_nodes": 0,
                     "reddit_ui_card_count": 0, "reddit_json_comment_nodes": 0,
                     "metadata": {"authenticated": True, "sourceURL": urls[0]}}]
    url = f"https://{host}/r/programming/comments/abc123/story/"
    provider = ResilientExtractProvider(
        primary_provider=Backend("firecrawl"), secondary_provider=Backend("local-browser"),
        secondary_backend="local-browser", tertiary_provider=Backend("brightdata-unlocker"),
        tertiary_backend="brightdata-unlocker", prefer_secondary_domains=prefer,
        prefer_tertiary_domains=["reddit.com"], max_browser_fallbacks_per_call=1,
    )
    row = asyncio.run(provider.extract([url]))[0]
    assert calls == ["local-browser"]
    assert row["backend_used"] == "local-browser"
    assert row["attempted_backends"] == ["local-browser"]
    assert row["coverage"] == "full"


@pytest.mark.parametrize("failure", [
    {"content": "", "error": "cdp_unavailable"},
    {"content": "", "error": "Browser HTTP 403"},
    {"content": "Thread\nComments Section\nFailed to load comments"},
    {"content": "", "error": "navigation_timeout", "human_action": "login_required"},
])
def test_reddit_local_failure_never_rescues_through_other_backends(failure):
    calls = []
    class Backend:
        def __init__(self, name): self.name = name
        async def extract(self, urls, **_kwargs):
            calls.append(self.name)
            if self.name != "local-browser":
                raise AssertionError("unsafe Reddit fallback")
            return [{"url": urls[0], **failure}]
    class Forbidden:
        def extract_many(self, urls): raise AssertionError("unsafe anonymous or managed fallback")
    url = "https://www.reddit.com/r/programming/comments/abc123/story/"
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Backend("firecrawl"), secondary_provider=Backend("local-browser"),
        secondary_backend="local-browser", tertiary_provider=Backend("brightdata-unlocker"),
        tertiary_backend="brightdata-unlocker", prefer_secondary_domains=["reddit.com"],
        browser_adapter=Forbidden(), free_rescue_adapter=Forbidden(),
        max_browser_fallbacks_per_call=1, max_keyless_fallbacks_per_call=1,
    ).extract([url]))[0]
    assert calls == ["local-browser"]
    assert row["attempted_backends"] == ["local-browser"]
    assert row["backend_used"] == "local-browser"
    assert row["coverage"] in {"unverified", "blocked"}
    assert row["error"]


@pytest.mark.parametrize("code", ["worker_error", "navigation_timeout", "navigation_error", "cdp_unavailable"])
def test_reddit_transient_worker_failure_retries_once_in_signed_in_browser(code):
    calls = []
    class Local:
        name = "local-browser"
        async def extract(self, urls, **_kwargs):
            calls.append(urls[0])
            if len(calls) == 1:
                return [{"url": urls[0], "content": "", "error": "Local browser extract failed",
                         "error_code": code}]
            return [{"url": urls[0], "title": "Thread", "content": "0 Comments\nComments Section",
                     "reddit_reply_count": 0, "reddit_comment_count": 0,
                     "reddit_ui_certified": True, "reddit_ui_comment_nodes": 0,
                     "reddit_ui_card_count": 0, "reddit_json_comment_nodes": 0,
                     "metadata": {"authenticated": True, "sourceURL": urls[0]}}]
    class Forbidden:
        async def extract(self, urls, **kwargs): raise AssertionError("anonymous backend called")
        def extract_many(self, urls): raise AssertionError("managed/free fallback called")
    url = "https://www.reddit.com/r/programming/comments/abc123/story/"
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Forbidden(), secondary_provider=Local(), secondary_backend="local-browser",
        tertiary_provider=Forbidden(), tertiary_backend="brightdata-unlocker",
        browser_adapter=Forbidden(), free_rescue_adapter=Forbidden(),
        max_browser_fallbacks_per_call=1, max_keyless_fallbacks_per_call=1,
    ).extract([url]))[0]
    assert calls == [url, url]
    assert row["content"] == "0 Comments\nComments Section"
    assert row["coverage"] == "full"
    assert row["attempted_backends"] == ["local-browser", "local-browser"]


def test_reddit_two_transient_worker_failures_stop_without_anonymous_fallback():
    calls = []
    class Local:
        name = "local-browser"
        async def extract(self, urls, **_kwargs):
            calls.append(urls[0])
            return [{"url": urls[0], "content": "", "error": "Local browser extract failed",
                     "error_code": "worker_error"}]
    url = "https://www.reddit.com/r/programming/comments/abc123/story/"
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=StubPrimary(), secondary_provider=Local(), secondary_backend="local-browser",
    ).extract([url]))[0]
    assert calls == [url, url]
    assert row["error"] and row["coverage"] == "unverified"
    assert row["attempted_backends"] == ["local-browser", "local-browser"]


def test_reddit_partial_stays_local_and_partial():
    class Local:
        name = "local-browser"
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "title": "Thread",
                     "content": "Comments Section\nu/reader\nA substantive reply to this thread",
                     "reddit_reply_count": 1, "reddit_comment_count": 5, "partial": True}]
    url = "https://reddit.com/r/programming/comments/abc123/story/"
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=StubPrimary(), secondary_provider=Local(), secondary_backend="local-browser",
        max_browser_fallbacks_per_call=0,
    ).extract([url]))[0]
    assert row["attempted_backends"] == ["local-browser"]
    assert row["coverage"] == "partial" and row["partial"] is True


@pytest.mark.parametrize("backend", ["", "brightdata-unlocker"])
def test_reddit_without_configured_local_browser_fails_without_primary(backend):
    class Forbidden:
        async def extract(self, urls, **_kwargs): raise AssertionError("unsafe provider called")
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Forbidden(), secondary_provider=Forbidden(), secondary_backend=backend,
        max_browser_fallbacks_per_call=0,
    ).extract(["https://reddit.com/r/python/"]))[0]
    assert row["error"] and row["content"] == ""
    assert row["attempted_backends"] == []


@pytest.mark.parametrize("url", [
    "https://reddit.com/r/python/new/.rss?limit=30",
    "https://www.reddit.com/r/python/.rss",
])
def test_reddit_rss_errors_without_anonymous_or_paid_routes(url):
    class Forbidden:
        def extract_many(self, urls): raise AssertionError("anonymous RSS called")
        async def extract(self, urls, **_kwargs): raise AssertionError("unsafe provider called")
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=Forbidden(), secondary_provider=Forbidden(), secondary_backend="local-browser",
        direct_atom_adapter=Forbidden(), browser_adapter=Forbidden(),
    ).extract([url]))[0]
    assert "$HERMES_HOME/scripts/reddit_weekly_archive.py" in row["error"]
    assert row["attempted_backends"] == []


def test_reddit_local_redirect_off_site_fails_closed():
    class Local:
        name = "local-browser"
        async def extract(self, urls, **_kwargs):
            return [{"url": urls[0], "title": "Thread", "content": "0 Comments\nComments Section",
                     "metadata": {"sourceURL": "https://example.com/public"},
                     "reddit_reply_count": 0, "reddit_comment_count": 0}]
    row = asyncio.run(ResilientExtractProvider(
        primary_provider=StubPrimary(), secondary_provider=Local(), secondary_backend="local-browser",
    ).extract(["https://reddit.com/r/python/comments/abc123/post/"]))[0]
    assert row["error"] and row["attempted_backends"] == ["local-browser"]
