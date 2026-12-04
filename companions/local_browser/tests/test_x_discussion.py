import hashlib
import importlib.util
import sys
import types
from pathlib import Path

sys.modules.setdefault('agent', types.ModuleType('agent'))
sys.modules.setdefault('agent.web_search_provider', types.ModuleType('agent.web_search_provider'))
setattr(sys.modules['agent.web_search_provider'], 'WebSearchProvider', type('WebSearchProvider', (), {}))
spec = importlib.util.spec_from_file_location('x_local_provider', Path(__file__).resolve().parents[1] / 'provider.py')
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
URL = 'https://x.com/TheDeFinvestor/status/2116510912991637934'
BODY = ('Post https://x.com/TheDeFinvestor/status/2116510912991637934\nDEX ratio\n'
        'Reply https://x.com/rektdiomedes/status/2116642614585782598\nWholesome 🤝')
CARDS = [{'id': '2116510912991637934', 'author':'TheDeFinvestor', 'body':'DEX ratio'},
         {'id': '2116642614585782598', 'author':'rektdiomedes', 'body':'Wholesome 🤝'}]


def test_x_live_discussion_bypasses_shared_full_result_cache():
    assert module.LocalBrowserProvider().requires_authenticated_origin(URL) is True
    assert module.LocalBrowserProvider().requires_authenticated_origin('https://example.org/article') is False


def test_local_x_returns_certified_same_page_cards_and_gate_metadata(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *args: dict(url=URL, final_url=URL, title='DEX ratio / X',
        content=BODY, x_ui_certified=True, x_ui_post_id=CARDS[0]['id'], x_ui_cards=CARDS,
        x_ui_reply_count=1, x_displayed_replies=36,
        x_login_gated_omitted_conversation=True, x_ui_remaining_controls=0,
        x_ui_unseen_hidden_cards=0, coverage='full', partial=False))
    row = module.LocalBrowserProvider().extract([URL])[0]
    assert row['content'] == BODY
    assert row['coverage'] == 'full'
    assert row['x_ui_certified'] is True
    assert row['x_ui_cards'] == CARDS
    assert row['x_login_gated_omitted_conversation'] is True


def test_long_x_discussion_certifies_exact_segment_without_emitting_large_card_bodies(monkeypatch):
    title = 'DEX ratio / X'
    cards = [CARDS[0], {**CARDS[1], 'body': 'X' * 43000 + ' END'}]
    note = ('[Hermes: browser-visible X discussion: 1 ID-backed replies; '
            'displayed reply counter: 36 (not an accessible-reply count); '
            'further conversation requires login and was not read.]')
    full = (title + '\n\nPost https://x.com/TheDeFinvestor/status/2116510912991637934\n'
            '@TheDeFinvestor\nDEX ratio\n\n'
            'Reply https://x.com/rektdiomedes/status/2116642614585782598\n'
            '@rektdiomedes\n' + cards[1]['body'] + '\n\n' + note)
    snapshot = hashlib.sha256(full.encode()).hexdigest()
    def worker(action, url, resume=None, content_offset=None):
        start = content_offset or 0
        return dict(url=URL, final_url=URL, title=title, content=full[start:start+40000],
            content_offset=start, content_total_chars=len(full), content_snapshot=snapshot,
            x_ui_certified=True, x_ui_post_id=CARDS[0]['id'], x_ui_cards=cards,
            x_ui_reply_count=1, x_displayed_replies=36,
            x_login_gated_omitted_conversation=True, x_ui_remaining_controls=0,
            x_ui_unseen_hidden_cards=0, coverage='full', partial=False)
    monkeypatch.setattr(module, '_worker', worker)
    first = module.LocalBrowserProvider().extract([URL])[0]
    second = module.LocalBrowserProvider().extract([URL], content_offset=40000)[0]
    assert first['coverage'] == second['coverage'] == 'full'
    assert first['content'] + second['content'] == full
    assert first['next_content_offset'] == 40000
    assert 'x_ui_cards' not in first and 'x_ui_cards' not in second
    assert len(first['content']) <= 40000 and len(second['content']) <= 40000


def test_x_segment_with_inconsistent_snapshot_stays_partial(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *_: dict(
        url=URL, final_url=URL, title='DEX ratio / X', content=BODY[:30],
        content_offset=0, content_total_chars=len(BODY), content_snapshot='a' * 64,
        x_ui_certified=True, x_ui_post_id=CARDS[0]['id'], x_ui_cards=CARDS,
        x_ui_reply_count=1, x_displayed_replies=36,
        x_login_gated_omitted_conversation=True, coverage='full'))
    row = module.LocalBrowserProvider().extract([URL])[0]
    assert row['coverage'] == 'partial'
    assert 'x_ui_certified' not in row


def test_local_x_does_not_trust_certified_flag_when_reply_body_missing(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *args: dict(url=URL, final_url=URL, title='DEX ratio / X',
        content=BODY.replace('Wholesome 🤝', ''), x_ui_certified=True, x_ui_post_id=CARDS[0]['id'],
        x_ui_cards=CARDS, x_ui_reply_count=1, x_displayed_replies=36,
        x_login_gated_omitted_conversation=True, coverage='full'))
    row = module.LocalBrowserProvider().extract([URL])[0]
    assert row['coverage'] != 'full'


def test_local_x_cross_post_redirect_discards_body(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *args: dict(url=URL,
        final_url='https://x.com/other/status/999', title='Other', content=BODY,
        x_ui_certified=True, x_ui_cards=CARDS, coverage='full'))
    row = module.LocalBrowserProvider().extract([URL])[0]
    assert row['content'] == ''
    assert row['error']
