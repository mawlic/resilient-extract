import hashlib
import importlib.util

import pytest
from pathlib import Path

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


SIGNED_BODY = ('Post https://x.com/TheDeFinvestor/status/2116510912991637934\n@TheDeFinvestor\nDEX ratio\n\n'
               'Reply https://x.com/rektdiomedes/status/2116642614585782598\n@rektdiomedes\nWholesome 🤝\n\n'
               '[Hermes: browser-visible X discussion: 1 ID-backed replies; displayed reply counter: 36 '
               '(not an accessible-reply count); ' + module.X_SIGNED_IN_NOTE + '.]')


def _signed_worker(**overrides):
    data = dict(url=URL, final_url=URL, title='DEX ratio / X', content=SIGNED_BODY,
                x_ui_certified=True, x_ui_post_id=CARDS[0]['id'], x_ui_cards=CARDS,
                x_ui_reply_count=1, x_displayed_replies=36, x_signed_in=True,
                x_login_gated_omitted_conversation=False, x_media_only_cards=0,
                x_ui_remaining_controls=0, x_ui_unseen_hidden_cards=0, x_ui_unverified_reason=None,
                coverage='full', partial=False)
    data.update(overrides)
    return lambda *args: dict(data)


def test_signed_in_thread_certifies_without_a_login_gate(monkeypatch):
    monkeypatch.setattr(module, '_worker', _signed_worker())
    row = module.LocalBrowserProvider().extract([URL])[0]
    assert row['coverage'] == 'full'
    assert row['x_ui_certified'] is True
    assert row['x_signed_in'] is True
    assert row['x_login_gated_omitted_conversation'] is False
    assert module.X_SIGNED_IN_NOTE in row['content']


@pytest.mark.parametrize('gated,signed_in', [(False, False), (True, True)])
def test_neither_or_both_completeness_claims_stay_partial(monkeypatch, gated, signed_in):
    monkeypatch.setattr(module, '_worker', _signed_worker(
        x_login_gated_omitted_conversation=gated, x_signed_in=signed_in,
        content=SIGNED_BODY if not gated else BODY))
    row = module.LocalBrowserProvider().extract([URL])[0]
    assert row['coverage'] == 'partial'
    assert 'x_ui_certified' not in row


def test_signed_in_long_thread_certifies_each_segment_with_the_signed_in_note(monkeypatch):
    cards = [CARDS[0], {**CARDS[1], 'body': 'X' * 43000 + ' END'}]
    title = 'DEX ratio / X'
    full = (title + '\n\nPost https://x.com/TheDeFinvestor/status/2116510912991637934\n@TheDeFinvestor\nDEX ratio\n\n'
            'Reply https://x.com/rektdiomedes/status/2116642614585782598\n@rektdiomedes\n' + cards[1]['body'] + '\n\n'
            + module._x_discussion_note(cards, 36, module.X_SIGNED_IN_NOTE))
    snapshot = hashlib.sha256(full.encode()).hexdigest()
    def worker(action, url, resume=None, content_offset=None):
        start = content_offset or 0
        return dict(url=URL, final_url=URL, title=title, content=full[start:start+40000],
            content_offset=start, content_total_chars=len(full), content_snapshot=snapshot,
            x_ui_certified=True, x_ui_post_id=CARDS[0]['id'], x_ui_cards=cards, x_ui_reply_count=1,
            x_displayed_replies=36, x_signed_in=True, x_login_gated_omitted_conversation=False,
            coverage='full', partial=False)
    monkeypatch.setattr(module, '_worker', worker)
    first = module.LocalBrowserProvider().extract([URL])[0]
    second = module.LocalBrowserProvider().extract([URL], content_offset=40000)[0]
    assert first['coverage'] == second['coverage'] == 'full'
    assert first['content'] + second['content'] == full


def test_unfinished_thread_reports_the_reason_in_the_partial_note(monkeypatch):
    monkeypatch.setattr(module, '_worker', _signed_worker(
        x_ui_certified=False, coverage='partial', partial=True,
        x_ui_unverified_reason='2 reply-revealing controls remain unexpanded'))
    row = module.LocalBrowserProvider().extract([URL])[0]
    assert row['coverage'] == 'partial'
    assert 'x_ui_certified' not in row
    assert row['content'].endswith('[Hermes: X browser-visible reply census could not be certified; '
                                   'partial discussion: 2 reply-revealing controls remain unexpanded.]')


def test_signed_in_thread_is_reported_as_an_authenticated_session(monkeypatch):
    monkeypatch.setattr(module, '_worker', _signed_worker())
    row = module.LocalBrowserProvider().extract([URL])[0]
    assert row['metadata']['authenticated'] is True
    monkeypatch.setattr(module, '_worker', _signed_worker(x_signed_in=False, x_login_gated_omitted_conversation=True, content=BODY))
    row = module.LocalBrowserProvider().extract([URL])[0]
    assert 'authenticated' not in row['metadata']
