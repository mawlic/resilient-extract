from __future__ import annotations

import sqlite3
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if "agent.web_search_provider" not in sys.modules:
    try:
        import agent.web_search_provider  # noqa: F401
    except ModuleNotFoundError:
        agent_module = types.ModuleType("agent")
        web_module = types.ModuleType("agent.web_search_provider")
        web_module.WebSearchProvider = type("WebSearchProvider", (), {})
        agent_module.__path__ = []
        sys.modules.setdefault("agent", agent_module)
        sys.modules["agent.web_search_provider"] = web_module

from human_action import HumanActionOutbox, safe_action_url


def test_safe_ticket_link_drops_secrets_and_private_targets():
    assert safe_action_url("https://market.yandex.ru/card/item?token=SECRET#fragment") == (
        "market.yandex.ru", "https://market.yandex.ru/")
    assert safe_action_url("https://example.org/oauth/callback/opaque?code=abc") == (
        "example.org", "https://example.org/")
    assert safe_action_url("https://example.org/invite/super-private-link-ABC123") == (
        "example.org", "https://example.org/")
    assert safe_action_url("https://example.org/magic/abc123") == (
        "example.org", "https://example.org/")
    assert safe_action_url("https://user:password@example.org/product") is None
    assert safe_action_url("https://127.0.0.1/private") is None
    assert safe_action_url("http://www.ozon.ru/product/123") is None


def test_outbox_concurrent_requests_dedupe_by_site_and_kind(tmp_path: Path):
    db = HumanActionOutbox(tmp_path / "state" / "outbox.sqlite", tmp_path / "kanban.db")
    urls = [f"https://www.ozon.ru/product/{index}?auth=secret" for index in range(12)]
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda u: db.enqueue(u, "captcha"), urls))
    assert sum(results) == 1
    rows = db.due()
    assert len(rows) == 1 and rows[0]["site"] == "www.ozon.ru"
    assert "secret" not in rows[0]["url"]
    assert (db.path.stat().st_mode & 0o777) == 0o600
    assert db.enqueue(urls[0], "navigation_timeout") is False


def test_ticket_receipt_is_persisted_and_rejects_invalid_urls(tmp_path: Path):
    db = HumanActionOutbox(tmp_path / 'outbox.sqlite', tmp_path / 'kanban.db')
    url = 'https://www.google.com/page?secret=omitted'
    assert db.has_active_ticket(url, 'auth_unavailable') is False
    assert db.enqueue(url, 'auth_unavailable') is True
    assert db.has_active_ticket(url, 'auth_unavailable') is True
    assert db.has_active_ticket(url, 'captcha') is False
    assert db.has_active_ticket('https://user:pass@www.google.com/page', 'auth_unavailable') is False
    assert db.enqueue('https://user:pass@www.google.com/page', 'auth_unavailable') is False


def test_sent_ticket_rearms_only_after_kanban_card_is_done(tmp_path: Path):
    board = tmp_path / "kanban.db"
    with sqlite3.connect(board) as conn:
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO tasks VALUES ('t_one', 'blocked')")
    db = HumanActionOutbox(tmp_path / "outbox.sqlite", board)
    url = "https://market.yandex.ru/card/123?private=1"
    assert db.enqueue(url, "login_required") is True
    row = db.due()[0]
    assert db.transition(row["site"], row["kind"], row["generation"], "task_created", task_id="t_one")
    assert db.transition(row["site"], row["kind"], row["generation"], "verify_pending", message_id="$event")
    assert db.transition(row["site"], row["kind"], row["generation"], "sent")
    assert db.due() == []
    assert db.enqueue(url, "login_required") is False
    with sqlite3.connect(board) as conn:
        conn.execute("UPDATE tasks SET status='done' WHERE id='t_one'")
    assert db.enqueue(url, "login_required") is True
    row = db.due()[0]
    assert row["generation"] == 2 and row["status"] == "pending"
    assert row["task_id"] is None and row["message_id"] is None
