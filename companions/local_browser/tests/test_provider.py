import asyncio
import importlib.util
import json
import subprocess
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('local_browser_provider', root/'provider.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
Provider = module.LocalBrowserProvider


@pytest.fixture(autouse=True)
def isolate_worker_env(monkeypatch):
    # Keep the actual Hermes package importable while worker tests use an
    # isolated environment with no inherited browser configuration.
    from hermes_constants import get_hermes_home
    monkeypatch.setattr(module, '_worker_env', lambda path: {
        'HERMES_WEB_TAB_LEASE': str(path), 'HERMES_HOME': str(get_hermes_home()),
        'HERMES_LOCAL_BROWSER_CDP_PORT': module._tab_lease.cdp_port()})


def test_reddit_partial_segment_preserves_exact_body_and_offsets_for_core(monkeypatch):
    url = 'https://www.reddit.com/r/singularity/comments/1xhtwjm/thread/'
    body = 'Thread\nComments Section\nu/reader\nReadable body'
    monkeypatch.setattr(module, '_worker', lambda *args: {
        'url': url, 'final_url': url, 'title': 'Thread', 'authenticated': True,
        'content': body, 'content_offset': 0, 'content_total_chars': len(body),
        'reddit_source': 'authenticated-json', 'reddit_reply_count': 1,
        'reddit_json_comment_nodes': 1, 'reddit_ui_comment_nodes': 1,
        'reddit_ui_certified': False, 'remaining_more_replies': 2,
        'partial': True, 'coverage': 'partial',
        'reddit_continuation': {'route': '/svc/shreddit/more-comments/r/singularity/t3_1xhtwjm',
                                'queue': [{'src': '/svc/shreddit/more-comments/r/singularity/t3_1xhtwjm',
                                           'cursor': 'opaque'}]}})
    row = Provider().extract([url])[0]
    assert row['content'] == body
    assert row['content_offset'] == 0
    assert row['content_total_chars'] == len(body)
    assert row['reddit_continuation_token']
    assert row['coverage'] == 'partial'


def test_reddit_cursor_continuation_token_stays_private_and_resumes_exact_url(monkeypatch):
    url = 'https://www.reddit.com/r/singularity/comments/1xhtwjm/thread/'
    seen = []
    state = {'route': '/svc/shreddit/more-comments/r/singularity/t3_1xhtwjm',
             'queue': [{'src': '/svc/shreddit/more-comments/r/singularity/t3_1xhtwjm', 'cursor': 'secret-cursor'}]}
    def worker(action, target, resume=None, content_offset=None, max_requests=None, binding=None):
        seen.append((action, target, resume))
        base = {'url': url, 'title': 'Thread', 'final_url': url,
                'content': 'Thread\nComments Section\nu/reader\nReadable body',
                'reddit_source': 'authenticated-json', 'reddit_reply_count': 1,
                'reddit_json_comment_nodes': 1, 'reddit_ui_comment_nodes': 1,
                'reddit_ui_certified': bool(resume), 'reddit_ui_remaining_controls': 0 if resume else 1,
                'reddit_comments': [{'id':'a','author':'reader','body':'Readable body','state':'active'}]}
        if resume: return {**base, 'coverage':'full', 'partial':False}
        return {**base, 'coverage':'partial', 'partial':True, 'reddit_continuation':state}
    monkeypatch.setattr(module,'_worker',worker)
    first=Provider().extract([url])[0]
    token=first['reddit_continuation_token']
    assert 'secret-cursor' not in json.dumps(first)
    assert token not in json.dumps(state)
    wrong=Provider().extract(['https://www.reddit.com/r/other/comments/1xhtwjm/thread/'],
                             continuation_token=token)[0]
    assert wrong['error_code']=='invalid_continuation'
    assert len(seen)==1
    second=Provider().extract([url],continuation_token=token)[0]
    assert second['coverage']=='full'
    assert seen[1][2]==state
    assert 'reddit_continuation_token' not in second


def test_reddit_is_protected_and_signed_in_provenance_is_reported(monkeypatch):
    url='https://www.reddit.com/r/singularity/comments/1xhtwjm/thread/'
    assert Provider().requires_authenticated_origin(url) is True
    monkeypatch.setattr(module,'_worker',lambda *_:{
        'url':url,'final_url':url,'title':'Thread','authenticated':True,
        'content':'Thread\nComments Section\nu/reader\nBody',
        'reddit_source':'authenticated-json','reddit_reply_count':1,
        'reddit_json_comment_nodes':1,'reddit_ui_comment_nodes':1,
        'reddit_ui_certified':True,'coverage':'full'})
    row=Provider().extract([url])[0]
    assert row['metadata']['authenticated'] is True
    assert row['protected_origin'] is True


def test_reddit_text_offset_reaches_worker_without_false_partial(monkeypatch):
    url='https://www.reddit.com/r/singularity/comments/1xhtwjm/thread/'
    calls=[]
    def worker(action,target,resume=None,content_offset=None,max_requests=None,binding=None):
        calls.append(content_offset)
        return {'url':url,'final_url':url,'title':'Thread','authenticated':True,
                'content':'u/reader\nFINAL_SUFFIX','content_offset':content_offset,
                'content_total_chars':1000050,'reddit_source':'authenticated-json',
                'reddit_reply_count':1,'reddit_json_comment_nodes':1,
                'reddit_ui_comment_nodes':1,'reddit_ui_certified':True,'coverage':'full'}
    monkeypatch.setattr(module,'_worker',worker)
    row=Provider().extract([url],content_offset=1000000)[0]
    assert calls==[1000000]
    assert row['coverage']=='full'
    assert row['content_offset']==1000000
    assert row['content_total_chars']==1000050
    assert row['next_content_offset']==1000000+len(row['content'])


def test_reddit_suffix_without_author_header_is_valid_when_authenticated_json_certifies_it(monkeypatch):
    url='https://www.reddit.com/r/singularity/comments/1xhtwjm/thread/'
    monkeypatch.setattr(module,'_worker',lambda *args:{
        'url':url,'final_url':url,'title':'Thread','authenticated':True,
        'content':'FINAL_SUFFIX','content_offset':75000,'content_total_chars':75012,
        'reddit_source':'authenticated-json','reddit_reply_count':2,
        'reddit_json_comment_nodes':2,'reddit_ui_comment_nodes':2,
        'reddit_ui_certified':True,'coverage':'full'})
    row=Provider().extract([url],content_offset=75000)[0]
    assert row['error'] is None if 'error' in row else True
    assert row['content']=='FINAL_SUFFIX'
    assert row['coverage']=='full'


def test_denied_json_ui_cursor_continuation_remains_available(monkeypatch):
    url='https://www.reddit.com/r/singularity/comments/1xhtwjm/thread/'
    monkeypatch.setattr(module,'_worker',lambda *_:{
        'url':url,'final_url':url,'title':'Thread','authenticated':True,
        'content':'Thread\nComments Section\nu/reader\nFirst body',
        'reddit_source':'authenticated-ui','reddit_reply_count':1,
        'reddit_ui_comment_nodes':1,'reddit_ui_certified':False,
        'reddit_ui_remaining_controls':1,'partial':True,'coverage':'partial',
        'reddit_continuation':{'route':'/svc/shreddit/more-comments/r/singularity/t3_1xhtwjm',
                               'queue':[{'cursor':'opaque'}]}})
    row=Provider().extract([url])[0]
    assert row['coverage']=='partial'
    assert row.get('reddit_continuation_token')


def test_search_empty_preserves_typed_engine_status_and_searched_query(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'results': [], 'searched_query': 'site:example.org',
        'engine_status': {'yandex': 'no-match', 'google': 'parser_gap'}})
    result = Provider().search('site:example.org/path')
    assert result['success'] is False
    assert result['data']['searched_query'] == 'site:example.org'
    assert result['data']['engine_status'] == {'yandex': 'no-match', 'google': 'parser_gap'}
    assert 'challenge' not in result['error'].lower()


def test_search_retries_transient_cdp_failure_once_before_free_rescue(monkeypatch):
    calls = []
    def worker(action, query):
        calls.append((action, query))
        if len(calls) == 1:
            return {'error': 'Local browser search failed: cdp_unavailable',
                    'error_code': 'cdp_unavailable'}
        return {'results': [{'url': 'https://example.org/', 'title': 'Example',
                             'snippet': 'Recovered', 'engine': 'google'}],
                'engine_status': {'yandex': 'error', 'google': 'ok'}}
    monkeypatch.setattr(module, '_worker', worker)
    monkeypatch.setattr(module, '_wait_for_cdp', lambda: True, raising=False)
    result = Provider().search('test search')
    assert result['success'] is True
    assert calls == [('search', 'test search'), ('search', 'test search')]
    assert result['data']['web'][0]['url'] == 'https://example.org/'


def test_cdp_readiness_wait_checks_loopback_endpoint_without_credentials(monkeypatch):
    calls = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self, *_): return b'{"webSocketDebuggerUrl":"ws://127.0.0.1:9224/devtools/browser/ok"}'
    def open_url(url, timeout):
        calls.append((url, timeout))
        return Response()
    monkeypatch.setattr(module, 'urlopen', open_url)
    assert module._wait_for_cdp() is True
    assert calls == [('http://127.0.0.1:9224/json/version', 1)]


def test_search_uses_local_worker_and_returns_results(monkeypatch):
    calls=[]
    def run(cmd, **kwargs):
        calls.append((cmd,kwargs))
        return types.SimpleNamespace(returncode=0, stdout=json.dumps({'results':[{'url':'https://example.org/','title':'Example','snippet':'Found'}]}),stderr='')
    monkeypatch.setattr(module.subprocess,'run',run)
    result=Provider().search('Hermes Agent',limit=3)
    assert result['success'] is True
    assert result['data']['web'][0]['url']=='https://example.org/'
    assert calls[0][0][1:3]==[str(root/'browser_worker.js'),'search']
    assert calls[0][0][-1]=='Hermes Agent'
    assert all('ssh' not in x for x in calls[0][0])


def test_concurrent_calls_share_one_browser_worker_budget(monkeypatch):
    active = 0
    maximum = 0
    lock = threading.Lock()
    def run(_cmd, **_kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        try:
            time.sleep(0.08)
            return types.SimpleNamespace(returncode=0, stdout='{}', stderr='')
        finally:
            with lock:
                active -= 1
    monkeypatch.setattr(module.subprocess, 'run', run)
    with ThreadPoolExecutor(max_workers=5) as pool:
        rows = list(pool.map(lambda i: module._worker('search', f'query {i}'), range(5)))
    assert len(rows) == 5
    assert maximum <= 2


def test_extract_uses_local_worker_and_rejects_private_url(monkeypatch):
    calls=[]
    def run(cmd, **kwargs):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0,stdout=json.dumps({'url':'https://example.org/page','title':'Page','content':'Full comments body','final_url':'https://example.org/page'}),stderr='')
    monkeypatch.setattr(module.subprocess,'run',run)
    results=Provider().extract(['http://127.0.0.1:9224/json','https://example.org/page'])
    assert len(calls)==1 and calls[0][2]=='extract'
    assert results[0]['error'].startswith('Local browser refused')
    assert results[1]['content']=='Full comments body'
    assert results[1]['backend_used']=='local-browser'


def test_public_google_cloud_docs_do_not_require_account_or_enqueue_a_ticket(monkeypatch):
    url = 'https://docs.cloud.google.com/vpc/network-pricing'
    calls = []
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': url, 'final_url': url, 'title': 'Network pricing',
        'content': 'Public pricing details', 'coverage': 'unverified'})
    monkeypatch.setattr(module, '_enqueue_auth_failure', lambda *args: calls.append(args))
    row = Provider().extract([url])[0]
    assert row['content'] == 'Public pricing details'
    assert row['metadata'].get('authenticated') is None
    assert not calls
    assert Provider().requires_authenticated_origin(url)  # core still suppresses disk cache/spill.


def test_public_cloud_docs_rejects_noncanonical_origin_before_worker(monkeypatch):
    calls = []
    monkeypatch.setattr(module, '_worker', lambda *args: calls.append(args))
    for url in ('http://docs.cloud.google.com/guide',
                'https://user@docs.cloud.google.com/guide',
                'https://docs.cloud.google.com:8443/guide'):
        row = Provider().extract([url])[0]
        assert row['content'] == '' and row['error']
        assert not row.get('human_action')
    assert calls == []


def test_public_google_cloud_docs_login_shell_never_emits_a_human_ticket(monkeypatch):
    url = 'https://docs.cloud.google.com/vpc/network-pricing'
    calls = []
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'error': 'Browser login or verification shell', 'human_action': 'login_required'})
    monkeypatch.setattr(module, '_enqueue_auth_failure', lambda *args: calls.append(args))
    row = Provider().extract([url])[0]
    assert row['content'] == '' and row['error']
    assert 'human_action' not in row
    assert not calls


def test_public_google_cloud_docs_redirected_to_google_account_discard_body(monkeypatch):
    url = 'https://docs.cloud.google.com/vpc/network-pricing'
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': url, 'final_url': 'https://accounts.google.com/v3/signin/identifier',
        'title': 'Private', 'content': 'SECRET_ACCOUNT_BODY', 'authenticated': True})
    row = Provider().extract([url])[0]
    assert row['error_code'] == 'auth_unverified'
    assert 'SECRET_ACCOUNT_BODY' not in str(row)


def test_protected_text_offset_preserves_exact_segment_without_disk_notes(monkeypatch):
    url = 'https://docs.cloud.google.com/vpc/network-pricing'
    calls = []
    def worker(action, target, resume=None, content_offset=None):
        calls.append((action, target, content_offset))
        return {'url': url, 'final_url': url, 'title': 'Network pricing',
                'content': '😀' * 39000, 'content_offset': content_offset or 0,
                'content_total_chars': 79000, 'coverage': 'partial', 'partial': True}
    monkeypatch.setattr(module, '_worker', worker)
    first = Provider().extract([url])[0]
    second = Provider().extract([url], content_offset=39000)[0]
    assert calls == [('extract', url, None), ('extract', url, 39000)]
    assert first['content'] == '😀' * 39000
    assert first['next_content_offset'] == 39000
    assert second['content'] == '😀' * 39000
    assert second['content_offset'] == 39000
    assert second['next_content_offset'] == 78000
    assert all(len(row['content']) <= 40000 for row in (first, second))
    assert all('#hermes-extract-offset' not in str(row) for row in (first, second))


def test_segment_snapshot_reaches_caller_without_being_written_to_disk(monkeypatch):
    url = 'https://docs.cloud.google.com/vpc/network-pricing'
    snapshot = 'a' * 64
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': url, 'final_url': url, 'title': 'Network pricing',
        'content': 'Page text', 'content_offset': 0, 'content_total_chars': 80000,
        'content_snapshot': snapshot, 'coverage': 'unverified'})
    row = Provider().extract([url])[0]
    assert row['content_snapshot'] == snapshot
    assert row['protected_origin'] is True
    assert row['content'] == 'Page text'


def test_mismatched_or_oversized_text_segment_fails_closed(monkeypatch):
    url = 'https://docs.cloud.google.com/vpc/network-pricing'
    for offset, content, total in ((1, 'private body', 100),
                                   (0, 'P' * 40001, 80000),
                                   (0, 'P' * 40, 20)):
        monkeypatch.setattr(module, '_worker', lambda *_: {
            'url': url, 'final_url': url, 'title': 'Network pricing',
            'content': content, 'content_offset': offset,
            'content_total_chars': total, 'coverage': 'full'})
        row = Provider().extract([url])[0]
        assert row['error_code'] == 'invalid_continuation'
        assert 'private body' not in str(row)
        assert row['content'] == ''


def test_requested_offset_requires_worker_segment_metadata(monkeypatch):
    url = 'https://docs.cloud.google.com/vpc/network-pricing'
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': url, 'final_url': url, 'title': 'Network pricing',
        'content': 'private body', 'coverage': 'full'})
    row = Provider().extract([url], content_offset=40000)[0]
    assert row['error_code'] == 'invalid_continuation'
    assert row['content'] == ''


def test_public_long_page_segments_without_false_full_or_cut_middle(monkeypatch):
    url = 'https://example.org/article'
    text = 'A' * 400000 + 'MIDDLE' + 'Z' * 300000 + 'FINAL_SUFFIX'
    def worker(action, target, resume=None, content_offset=None):
        offset = content_offset or 0
        return {'url': url, 'final_url': url, 'title': 'Article',
                'content': text[offset:offset+400000], 'content_offset': offset,
                'content_total_chars': len(text), 'coverage': 'full'}
    monkeypatch.setattr(module, '_worker', worker)
    offset = 0
    chunks = []
    while offset < len(text):
        row = Provider().extract([url], content_offset=offset)[0] if offset else Provider().extract([url])[0]
        chunks.append(row['content'])
        assert row['coverage'] == 'full'
        offset = row.get('next_content_offset', len(text))
    assert ''.join(chunks) == text


def test_long_google_cloud_docs_chunk_has_next_url_in_default_tool_body_without_spill(monkeypatch):
    url = 'https://docs.cloud.google.com/vpc/network-pricing'
    body = 'A' * 12000
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': url, 'final_url': url, 'title': 'Network pricing', 'content': body,
        'coverage': 'partial', 'partial': True, 'text_offset': 0, 'text_total': 76012,
        'next_text_url': url + '#hermes-extract-offset=12000'})
    row = Provider().extract([url])[0]
    assert row['coverage'] == 'partial'
    assert row['metadata'].get('authenticated') is None
    assert Provider().requires_authenticated_origin(url)
    assert row['protected_origin'] is True
    assert row['raw_content'].startswith(body)
    assert url + '#hermes-extract-offset=12000' in row['raw_content']
    assert len(row['raw_content']) < 15000


def test_protected_google_cloud_chunk_survives_core_tool_without_disk_spill(monkeypatch):
    from tools import web_tools_truncate
    url = 'https://docs.cloud.google.com/vpc/network-pricing'
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': url, 'final_url': url, 'title': 'Network pricing',
        'content': 'C' * 12000, 'coverage': 'partial', 'partial': True,
        'text_offset': 0, 'text_total': 60000,
        'next_text_url': url + '#hermes-extract-offset=12000'})
    monkeypatch.setattr(web_tools_truncate, '_store_full_text',
                        lambda *_: pytest.fail('Protected origin must not spill to disk'))
    row = Provider().extract([url])[0]
    web_tools_truncate._truncate_results([row], 15000,
        {'pages_truncated': 0, 'truncation_metrics': []})
    assert row['content'] == row['raw_content']
    assert '#hermes-extract-offset=12000' in row['content']
    larger, truncated = web_tools_truncate._truncate_with_footer(
        'D' * 25000, url, 15000, protected_origin=True)
    assert truncated and 'Full text not stored' in larger


def test_public_long_page_keeps_suffix_for_tool_spill_but_protected_origin_stays_bounded(monkeypatch):
    body = 'A' * 44000 + ' ARTICLE_END'
    monkeypatch.setattr(module, '_worker', lambda _action, url: {
        'url': url, 'final_url': url, 'title': 'Story', 'content': body,
        'authenticated': True, 'coverage': 'full'})
    public = Provider().extract(['https://example.org/story'])[0]
    protected = Provider().extract(['https://www.google.com/story'])[0]
    assert public['raw_content'].endswith('ARTICLE_END')
    assert public['coverage'] == 'full'
    assert protected['coverage'] == 'partial'
    assert len(protected['raw_content']) <= 40000


def test_paginated_article_partial_note_does_not_claim_text_truncation(monkeypatch):
    url = 'https://example.org/story'
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': url, 'final_url': url, 'title': 'Story', 'content': 'Story body',
        'coverage': 'partial', 'partial': True})
    row = Provider().extract([url])[0]
    assert row['coverage'] == 'partial'
    assert 'truncated' not in row['content']


def test_reddit_web_extract_preserves_long_thread_for_tool_spill_and_archiver(monkeypatch):
    url = 'https://www.reddit.com/r/programming/comments/abc123/story/'
    body = 'Story\n\n' + 'A' * 44000 + '\nComments Section\nu/reader\nReadable reply'
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': url, 'final_url': url, 'title': 'Story', 'content': body,
        'reddit_reply_count': 1, 'reddit_comment_count': 1, 'coverage': 'full', 'partial': False})
    regular = Provider().extract([url])[0]
    archived = Provider().extract([url], archive_full=True)[0]
    assert not regular.get('partial')
    assert regular['coverage'] == 'full'
    assert regular['content'] == body
    assert archived['coverage'] == 'full'
    assert archived['content'] == body

@pytest.mark.parametrize("kind", ["captcha", "login_required", "verification_required"])
def test_extract_preserves_typed_human_action_without_body_or_form_values(monkeypatch, kind):
    monkeypatch.setattr(module, "_worker", lambda *_args: {
        "error": "Browser challenge page", "human_action": kind,
        "content": "", "url": "https://www.google.com/account",
    })
    monkeypatch.setattr(module, "_enqueue_auth_failure", lambda *_args: None)
    row = Provider().extract(["https://www.google.com/account"])[0]
    assert row["human_action"] == kind
    assert row["content"] == ""
    assert row["backend_used"] == "local-browser"


@pytest.mark.parametrize('url', [
    'https://www.google.com/search?q=x', 'https://google.ru/', 'https://yandex.ru/',
    'https://yandex.kz/', 'https://ya.ru/', 'https://market.yandex.ru/card/product',
])
def test_targeted_extract_requires_worker_attestation_and_marks_only_verified_rows(monkeypatch, url):
    monkeypatch.setattr(module, '_worker', lambda *_: {'final_url': url, 'title': 'Page', 'content': 'Page body'})
    rejected = Provider().extract([url])[0]
    assert rejected['content'] == ''
    assert rejected['error_code'] == 'auth_unverified'
    assert 'authenticated' not in rejected.get('metadata', {})
    monkeypatch.setattr(module, '_worker', lambda *_: {'final_url': url, 'title': 'Page', 'content': 'Page body', 'authenticated': True})
    verified = Provider().extract([url])[0]
    assert verified['content'] == 'Page body'
    assert verified['metadata']['authenticated'] is True


@pytest.mark.parametrize('final_url', ['https://mail.google.com/mail/u/0/',
                                      'https://www.google%EF%BC%8Ecom/account',
                                      'https://market.yandex.ru/my/orders',
                                      'https://www.ozon.ru/my/orders',
                                      'http://www.ozon.ru/my/orders'])
def test_public_redirect_to_account_origin_drops_worker_body_and_false_attestation(monkeypatch, final_url):
    url = 'https://example.org/redirect'
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': url, 'final_url': final_url, 'title': 'Account',
        'content': 'ACCOUNT_BODY_SENTINEL', 'authenticated': True,
    })
    row = Provider().extract([url])[0]
    assert row['content'] == ''
    assert 'ACCOUNT_BODY_SENTINEL' not in str(row)
    assert row['error_code'] == 'auth_unverified'
    assert 'metadata' not in row


def test_encoded_unicode_dot_is_attested_as_google_origin():
    assert module._attestation_site('https://www.google%EF%BC%8Ecom/account') == 'google'
    assert module._attestation_site('https://www.google.com./account') == 'google'


def test_public_request_rejects_protected_worker_url_even_when_final_url_missing(monkeypatch):
    url = 'https://example.org/redirect'
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': 'https://mail.google.com/mail/u/0/', 'content': 'ACCOUNT_BODY_SENTINEL',
        'authenticated': True})
    row = Provider().extract([url])[0]
    assert row['error_code'] == 'auth_unverified'
    assert row['content'] == ''


def test_typed_attestation_failure_preserves_human_action_without_claiming_authentication(monkeypatch):
    url = 'https://market.yandex.ru/'
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'error': 'Browser account intervention required', 'error_code': 'auth_verification_required',
        'human_action': 'verification_required', 'authenticated': True,
    })
    row = Provider().extract([url])[0]
    assert row['error_code'] == 'auth_verification_required'
    assert row['human_action'] == 'verification_required'
    assert row['content'] == ''
    assert 'authenticated' not in row.get('metadata', {})


def test_targeted_extract_rechecks_unverified_session_once_before_ticket(monkeypatch):
    url='https://market.yandex.ru/'
    calls=[]; notices=[]
    def worker(*_args):
        calls.append(True)
        if len(calls)==1:
            return {'error':'Browser signed-in account not verified','error_code':'auth_unverified'}
        return {'url':url,'final_url':url,'title':'Market','content':'Account storefront',
                'authenticated':True}
    monkeypatch.setattr(module,'_worker',worker)
    monkeypatch.setattr(module,'_enqueue_auth_failure',lambda *args:notices.append(args))
    row=Provider().extract([url])[0]
    assert len(calls)==2
    assert notices==[]
    assert row['metadata']['authenticated'] is True
    assert row['content']=='Account storefront'


def test_local_browser_declares_signed_in_origin_boundary_without_config():
    provider = Provider()
    assert provider.requires_authenticated_origin('https://www.ozon.ru/product/sku-2732119014/')
    assert provider.requires_authenticated_origin('https://myaccount.google.com/')
    assert not provider.requires_authenticated_origin('https://example.org/article')


def test_direct_ozon_extract_refuses_unattested_worker_and_tickets(monkeypatch):
    url = 'https://www.ozon.ru/product/sku-2732119014/'
    notices = []
    monkeypatch.setattr(module, '_worker', lambda *_: (_ for _ in ()).throw(AssertionError('unattested worker called')))
    monkeypatch.setattr(module, '_enqueue_auth_failure', lambda u, kind: notices.append((u, kind)))
    row = Provider().extract([url])[0]
    assert row['content'] == '' and row['error_code'] == 'auth_unverified'
    assert notices == [(url, 'auth_unavailable')]


def test_direct_local_extract_tickets_only_visible_auth_action(monkeypatch):
    url = 'https://market.yandex.ru/card/product'
    notices = []
    monkeypatch.setattr(module, '_enqueue_auth_failure', lambda u, kind: notices.append((u,kind)))
    monkeypatch.setattr(module, '_worker', lambda *_: {'error': 'Browser account intervention required',
        'human_action': 'login_required', 'error_code': 'auth_login_required'})
    row = Provider().extract([url])[0]
    assert row['error'] and row['content'] == ''
    assert notices == [(url, 'login_required')]
    monkeypatch.setattr(module, '_worker', lambda *_: {'final_url': url, 'title': 'Market',
        'content': 'Public storefront'})
    row = Provider().extract([url])[0]
    assert row['error_code'] == 'auth_unverified'
    assert notices == [(url, 'login_required')]


def test_extract_worker_is_bounded_separately_from_search(monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd[2], kwargs["timeout"]))
        return types.SimpleNamespace(returncode=0, stdout=json.dumps({
            "url": "https://example.org/page", "final_url": "https://example.org/page",
            "title": "Article", "content": "Article body", "results": [{
                "url": "https://example.org/page", "title": "Article"}],
        }), stderr="")

    monkeypatch.setattr(module.subprocess, "run", run)
    Provider().extract(["https://example.org/page"])
    Provider().extract(["https://myaccount.google.com/"])
    Provider().search("site:example.org article")
    assert calls == [("extract", 60), ("extract", 80), ("search", 85)]


def test_challenge_and_empty_search_are_errors(monkeypatch):
    monkeypatch.setattr(module.subprocess,'run',lambda *a,**k:types.SimpleNamespace(returncode=0,stdout='{"results":[],"challenge":true}',stderr=''))
    assert Provider().search('blocked')['success'] is False
    monkeypatch.setattr(module.subprocess,'run',lambda *a,**k:types.SimpleNamespace(returncode=0,stdout='{"url":"https://example.org/","title":"Just a moment","content":"Checking your browser"}',stderr=''))
    assert Provider().extract(['https://example.org/'])[0]['error']


def test_challenged_search_engine_does_not_ticket_when_other_engine_has_results(monkeypatch):
    monkeypatch.setattr(module, "_worker", lambda *_args: {
        "results": [{"url": "https://example.org/real", "title": "Real source", "engine": "google"}],
        "engine_status": {"yandex": "challenge", "google": "ok"},
        "engine_human_action": {"yandex": "captcha"},
    })
    calls = []
    monkeypatch.setattr(module, '_stage_search_handoff', lambda *args: calls.append(args))
    result = Provider().search("новости")
    assert calls == []
    assert result["success"] is True
    assert result["data"]["web"][0]["engine"] == "google"


def test_visible_search_challenge_without_live_handoff_does_not_report_ticket(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'results': [], 'challenge': True,
        'engine_status': {'yandex': 'challenge', 'google': 'error'},
        'engine_human_action': {'yandex': 'captcha'},
    })
    calls = []
    monkeypatch.setattr(module, '_stage_search_handoff', lambda *args: calls.append(args))
    result = Provider().search('blocked')
    assert result['success'] is False
    assert calls == []
    assert 'human_action_pending' not in result['data']


def test_unrendered_challenge_error_cannot_open_human_ticket(monkeypatch):
    monkeypatch.setattr(module, "_worker", lambda *_args: {
        "results": [{"url": "https://example.org/real", "title": "Real", "engine": "google"}],
        "engine_status": {"yandex": "error", "google": "ok"},
    })
    calls = []
    monkeypatch.setattr(module, '_stage_search_handoff', lambda *args: calls.append(args))
    result = Provider().search("новости")
    assert result["success"] is True and calls == []
    monkeypatch.setattr(module, "_worker", lambda *_args: {
        "results": [{"url": "https://example.org/real", "title": "Real", "engine": "google"}],
        "engine_status": {"yandex": "challenge", "google": "ok"},
    })
    result = Provider().search("новости")
    assert result["success"] is True and calls == []  # No visible-action signal.


def test_transfer_requires_current_epoch_and_exact_owned_tab(tmp_path):
    owned, other = 'A' * 32, 'B' * 32
    path = tmp_path / 'lease.txt'
    path.write_text(owned + '\n')
    assert not module._stage_search_handoff(tmp_path,'query',{'engine':'google','target':other},path,('agent',0))
    assert not module._stage_search_handoff(tmp_path,'query',{'engine':'google','target':owned},path,('agent',1))
    assert module._stage_search_handoff(tmp_path,'query',{'engine':'google','target':owned},path,('agent',0))
    row = module._handoff.Store(tmp_path).current()
    assert row['tab'] == owned
    assert row['state'] == 'pending'


def test_search_async_matches_sync(monkeypatch):
    monkeypatch.setattr(module.subprocess,'run',lambda *a,**k:types.SimpleNamespace(returncode=0,stdout='{"results":[{"url":"https://example.org/","title":"E"}]}',stderr=''))
    assert asyncio.run(Provider().search_async('q'))['success'] is True


def test_search_merges_both_engines_with_language_priority_and_provenance(monkeypatch):
    payload = {'results': [
        {'url': 'https://example.org/shared', 'title': 'Y shared', 'engine': 'yandex'},
        {'url': 'https://example.org/ru', 'title': 'Y only', 'engine': 'yandex'},
        {'url': 'https://example.org/shared', 'title': 'G shared', 'engine': 'google'},
        {'url': 'https://example.org/en', 'title': 'G only', 'engine': 'google'},
    ]}
    monkeypatch.setattr(module, '_worker', lambda *args: payload)
    ru = Provider().search('новости', limit=3)['data']['web']
    en = Provider().search('news', limit=3)['data']['web']
    assert [(r['title'], r['engine'], r['position']) for r in ru] == [
        ('Y shared', 'yandex', 1), ('Y only', 'yandex', 2), ('G only', 'google', 3)]
    assert [(r['title'], r['engine'], r['position']) for r in en] == [
        ('G shared', 'google', 1), ('G only', 'google', 2), ('Y only', 'yandex', 3)]


def test_search_exposes_each_engine_status_without_hiding_healthy_results(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *args: {
        'results': [{'url': 'https://example.org/news', 'title': 'News', 'engine': 'google'}],
        'engine_status': {'yandex': 'challenge', 'google': 'ok'},
    })
    result = Provider().search('новости')
    assert result['success'] is True
    assert result['data']['engine_status'] == {'yandex': 'challenge', 'google': 'ok'}


def test_search_surfaces_login_event_without_dropping_other_engine_results(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *args: {
        'results': [{'url': 'https://example.org/news', 'title': 'News', 'engine': 'google'}],
        'engine_status': {'yandex': 'login_required', 'google': 'ok'},
    })
    result = Provider().search('исходный запрос')
    assert result['success'] is True
    assert result['data']['web'][0]['engine'] == 'google'
    assert result['data']['auth_recovery_required'] == ['yandex']
    assert result['data']['engine_status']['yandex'] == 'login_required'


def test_search_with_only_login_event_is_not_generic_empty_error(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *args: {
        'results': [], 'engine_status': {'yandex': 'verification_required', 'google': 'no-match'},
    })
    result = Provider().search('исходный запрос')
    assert result['success'] is False
    assert result['data']['auth_recovery_required'] == ['yandex']
    assert result['data']['engine_status']['yandex'] == 'verification_required'
    assert 'sign-in' in result['error'].lower()


def test_search_exposes_broadened_query_to_caller(monkeypatch):
    query = 'Python 3.14 site:docs.python.org/3.14/whatsnew/'
    broadened = 'Python 3.14 site:docs.python.org'
    monkeypatch.setattr(module, '_worker', lambda *args: {
        'results': [{'url': 'https://docs.python.org/3/whatsnew/3.14.html',
                     'title': 'What is new', 'engine': 'google'}],
        'searched_query': broadened,
    })
    result = Provider().search(query)
    assert result['data']['searched_query'] == broadened
    assert result['data']['web'][0]['engine'] == 'google'


def test_no_match_error_does_not_claim_a_challenge(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *args: {'results': []})
    result = Provider().search('unlikely exact query')
    assert result['success'] is False
    assert 'challenge' not in result['error'].lower()


def test_search_drops_ad_redirects_before_limit(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *args: {'results': [
        {'url': 'https://yandex.com/an/count/abc', 'title': 'Ad', 'engine': 'yandex'},
        {'url': 'https://yandex.kz/search/?text=other', 'title': 'Related', 'engine': 'yandex'},
        {'url': 'https://www.google.com/search?q=other', 'title': 'Related', 'engine': 'google'},
        {'url': 'https://yandex.kz/an/count/abc', 'title': 'Sponsored', 'engine': 'yandex'},
        {'url': 'https://yabs.yandex.ru/count', 'title': 'Sponsored', 'engine': 'yandex'},
        {'url': 'https://www.google.com/aclk?ad=1', 'title': 'Ad', 'engine': 'google'},
        {'url': 'https://example.org/organic', 'title': 'Organic', 'engine': 'google'},
    ]})
    assert Provider().search('organic', limit=1)['data']['web'] == [{
        'url': 'https://example.org/organic', 'title': 'Organic', 'description': '',
        'engine': 'google', 'position': 1,
    }]


def test_reddit_partial_status_and_remaining_replies_survive_provider(monkeypatch):
    url = 'https://www.reddit.com/r/programming/comments/abc123/story/'
    monkeypatch.setattr(module, '_worker', lambda *args: {
        'url': url, 'final_url': url, 'title': 'Story : r/programming',
        'content': 'Story\nComments Section\nu/reader\nA real reply',
        'partial': True, 'coverage': 'partial', 'reddit_reply_count': 1,
        'remaining_more_replies': 4, 'expanded_replies_controls': 8,
    })
    result = Provider().extract([url])[0]
    assert result['partial'] is True
    assert result['coverage'] == 'partial'
    assert result['remaining_more_replies'] == 4
    assert 'A real reply' in result['content']
    assert 'more-replies controls remain' in result['content']
    assert not result.get('error')


def test_reddit_authenticated_json_reports_counts_without_claiming_every_comment(monkeypatch):
    url = 'https://www.reddit.com/r/programming/comments/abc123/story/'
    monkeypatch.setattr(module, '_worker', lambda *args: {
        'url': url, 'final_url': url, 'title': 'Story',
        'content': 'Story\nComments Section\nu/reader\nA real reply',
        'reddit_source': 'authenticated-json', 'reddit_reply_count': 114,
        'reddit_json_comment_nodes': 115, 'reddit_comment_count': 131,
        'coverage': 'partial', 'partial': True, 'remaining_more_replies': 0,
    })
    result = Provider().extract([url])[0]
    assert result['reddit_reply_count'] == 114
    assert result['reddit_json_comment_nodes'] == 115
    assert 'authenticated Reddit JSON' in result['content']
    assert '114' in result['content']
    assert 'visible replies' not in result['content']


def test_signed_in_reddit_counter_one_with_no_browser_cards_is_full_accessible_zero(monkeypatch):
    url='https://www.reddit.com/r/CryptoCurrency/comments/1xkork7/'
    monkeypatch.setattr(module, '_worker', lambda *args: {
        'url':url,'final_url':url,'title':'TA','authenticated':True,
        'content':'TA\nComments Section','reddit_source':'authenticated-json',
        'reddit_reply_count':0,'reddit_comment_count':1,
        'reddit_json_comment_nodes':0,'reddit_ui_comment_nodes':0,
        'reddit_ui_card_count':0,'reddit_ui_certified':True,
        'reddit_ui_remaining_controls':0,'remaining_more_replies':0,
        'coverage':'full','partial':False})
    row=Provider().extract([url])[0]
    assert row.get('error') is None
    assert row['coverage']=='full'
    assert row['reddit_comment_count']==1 and row['reddit_reply_count']==0


def test_signed_in_reddit_zero_json_and_zero_ui_is_full_without_literal_zero_heading(monkeypatch):
    url = 'https://www.reddit.com/r/hyperliquid1/comments/1xkesgi/'
    monkeypatch.setattr(module, '_worker', lambda *args: {
        'url':url, 'final_url':url, 'title':'HYPE buybacks',
        'content':'HYPE buybacks\n\nComments Section', 'authenticated':True,
        'reddit_source':'authenticated-json','reddit_reply_count':0,
        'reddit_comment_count':0,'reddit_json_comment_nodes':0,
        'reddit_ui_comment_nodes':0,'reddit_ui_remaining_controls':0,
        'remaining_more_replies':0,'coverage':'full','partial':False})
    row=Provider().extract([url])[0]
    assert row.get('error') is None
    assert row['coverage']=='full'
    assert row['reddit_reply_count']==0


def test_reddit_worker_zero_comment_evidence_is_full(monkeypatch):
    url = 'https://www.reddit.com/r/programming/comments/abc123/story/'
    monkeypatch.setattr(module, '_worker', lambda *args: {
        'url': url, 'final_url': url, 'title': 'Story', 'content': 'Story\n0 Comments\nComments Section',
        'reddit_reply_count': 0, 'reddit_comment_count': 0, 'coverage': 'full', 'partial': False,
    })
    result = Provider().extract([url])[0]
    assert result['coverage'] == 'full'
    assert result['reddit_reply_count'] == 0
    assert not result.get('error')


def test_worker_rejected_login_page_is_not_mistaken_for_content(monkeypatch):
    monkeypatch.setattr(module, '_worker', lambda *args: {
        'url': args[-1], 'content': 'Log In\nSign Up',
        'error': 'Browser login or consent shell',
    })
    url = 'https://x.com/someone/status/12345'
    result = Provider().extract([url])[0]
    assert result['error'] == 'Browser login or consent shell'
    assert result['content'] == ''


def test_transient_google_worker_error_does_not_raise_login_ticket(monkeypatch):
    tickets = []
    monkeypatch.setattr(module, '_enqueue_auth_failure', lambda url, kind: tickets.append(kind))
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'error': 'Local browser extract failed: worker_error', 'error_code': 'worker_error'})
    row = Provider().extract(['https://news.google.com/rss/articles/opaque'])[0]
    assert row['error_code'] == 'worker_error'
    assert row['content'] == ''
    assert tickets == []


def test_google_news_empty_shell_retries_without_login_ticket(monkeypatch):
    url = 'https://news.google.com/rss/articles/opaque?oc=5'
    tickets = []
    monkeypatch.setattr(module, '_enqueue_auth_failure', lambda page, kind: tickets.append(kind))
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': url, 'final_url': url, 'title': 'Google News', 'content': '',
        'authenticated': True})
    row = Provider().extract([url])[0]
    assert row['error_code'] == 'news_unresolved'
    assert row['content'] == '' and row['error']
    assert tickets == []


def test_google_news_verified_public_redirect_returns_url_only_handoff(monkeypatch):
    url = 'https://news.google.com/rss/articles/opaque?oc=5'
    publisher = 'https://example.org/story'
    monkeypatch.setattr(module, '_worker', lambda *_: {
        'url': url, 'resolved_url': publisher, 'authenticated': True})
    row = Provider().extract([url])[0]
    assert row['url'] == url and row['resolved_url'] == publisher
    assert row['content'] == '' and row['error_code'] == 'publisher_handoff'
    assert row['backend_used'] == 'local-browser'


def test_google_news_unattested_or_private_handoff_is_refused(monkeypatch):
    url = 'https://news.google.com/rss/articles/opaque?oc=5'
    for destination, authenticated in [('http://example.org/story', True),
                                       ('https://127.0.0.1/private', True),
                                       ('https://example.org/story', False)]:
        monkeypatch.setattr(module, '_worker', lambda *_: {
            'resolved_url': destination, 'authenticated': authenticated})
        row = Provider().extract([url])[0]
        assert row['error_code'] == 'auth_unverified'
        assert row['content'] == '' and 'resolved_url' not in row


def test_worker_subprocess_timeout_preserves_typed_category(monkeypatch):
    def timed_out(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs['timeout'])
    monkeypatch.setattr(module.subprocess, 'run', timed_out)
    row = Provider().extract(['https://example.org/story'])[0]
    assert row['error_code'] == 'worker_timeout'
    assert row['content'] == ''


def test_worker_protocol_failure_preserves_typed_category(monkeypatch):
    monkeypatch.setattr(module.subprocess, 'run', lambda *args, **kwargs:
                        types.SimpleNamespace(returncode=0, stdout='{"incomplete":', stderr=''))
    row = Provider().extract(['https://example.org/story'])[0]
    assert row['error_code'] == 'worker_protocol_error'
    assert row['content'] == ''


def test_worker_error_status_survives_nonzero_exit_without_leaking_url(monkeypatch):
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: types.SimpleNamespace(
        returncode=1,
        stdout=json.dumps({'error': 'page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE at https://example.org/status/403?token=secret'}),
        stderr='',
    ))
    result = Provider().extract(['https://example.org/status/403'])[0]
    assert 'HTTP response code failure' in result['error']
    assert 'token=secret' not in result['error']


def test_unknown_safe_worker_error_code_survives_to_extract_without_private_message(monkeypatch):
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: types.SimpleNamespace(
        returncode=1, stdout=json.dumps({'error_code': 'publisher_denied',
                                         'error': 'https://example.org/?token=secret'}), stderr=''))
    row = Provider().extract(['https://example.org/article'])[0]
    assert row['error_code'] == 'publisher_denied'
    assert 'secret' not in str(row)


@pytest.mark.parametrize('code', ['navigation_timeout', 'cdp_unavailable', 'navigation_error', 'worker_error'])
def test_worker_structured_failure_keeps_category_but_not_private_url(monkeypatch, code):
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: types.SimpleNamespace(
        returncode=1,
        stdout=json.dumps({'error_code': code, 'error': 'https://example.org/?token=secret'}),
        stderr='https://example.org/?token=secret',
    ))
    result = Provider().extract(['https://example.org/'])[0]
    assert result['error_code'] == code
    assert 'token=secret' not in result['error']
    assert 'token=secret' not in str(result)


@pytest.mark.parametrize('code,stage', [('cdp_unavailable', 'cdp_attach'), ('cdp_unavailable', 'cdp_target_closed'),
                                        ('parser_timeout', 'reddit_shell'), ('cdp_unavailable', 'https://example.org/private')])
def test_reddit_worker_failure_keeps_only_safe_stage(monkeypatch, code, stage):
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: types.SimpleNamespace(
        returncode=1, stderr='', stdout=json.dumps({'error_code': code, 'error_stage': stage})))
    row = Provider().extract(['https://www.reddit.com/r/test/comments/abc123/'])[0]
    assert row['error_code'] == code
    assert row['error'] == f'Local browser extract failed: {code}'
    assert row.get('error_stage') == (stage if not stage.startswith('https:') else None)


@pytest.mark.parametrize('detail,expected', [('empty_document', 'empty_document'), ('https://example.org/private', None)])
def test_shell_failure_detail_must_be_allowlisted(monkeypatch, detail, expected):
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: types.SimpleNamespace(
        returncode=1, stderr='', stdout=json.dumps({'error_code':'worker_error','error_stage':'reddit_shell','error_reason':detail})))
    row=Provider().extract(['https://www.reddit.com/r/test/comments/abc123/'])[0]
    assert row['error_stage']=='reddit_shell'
    assert row.get('error_reason')==expected


def test_archive_keeps_verified_post_and_pending_queue_at_deadline_without_readable_replies(monkeypatch):
    url = 'https://www.reddit.com/r/test/comments/abc123/'
    state = {'route': '/svc/shreddit/more-comments/r/test/t3_abc123', 'queue': [{'cursor': 'fixture'}]}
    data = {'url': url, 'final_url': url, 'title': 'Fixture', 'content': 'Fixture\nComments Section',
            'authenticated': True, 'coverage': 'partial', 'partial': True, 'reddit_source': 'authenticated-json',
            'reddit_post': {'id': 'abc123'}, 'reddit_comments': [], 'reddit_json_comment_nodes': 0,
            'reddit_reply_count': 0, 'reddit_comment_count': 1, 'remaining_more_replies': 1,
            'reddit_deadline_exhausted': True, 'reddit_continuation': state}
    monkeypatch.setattr(module, '_worker', lambda *args: dict(data))
    row = Provider().extract([url], archive_full=True)[0]
    assert row['coverage'] == 'partial' and row['reddit_deadline_exhausted'] is True
    assert row['reddit_post']['id'] == 'abc123' and row['reddit_comments'] == []
    assert row.get('reddit_continuation_token')
    assert 'error' in Provider().extract([url])[0]  # Public readers still require readable evidence.


@pytest.mark.parametrize('denial', [None, 401, 403, 429])
def test_archive_preserves_pending_verified_zero_reply_prefix_and_denial(monkeypatch, denial):
    url = 'https://www.reddit.com/r/test/comments/abc123/'
    state = {'route': '/svc/shreddit/more-comments/r/test/t3_abc123', 'queue': [{'cursor': 'fixture'}]}
    data = {'url': url, 'final_url': url, 'title': 'Fixture', 'content': 'Fixture\nComments Section',
            'authenticated': True, 'coverage': 'partial', 'partial': True, 'reddit_source': 'authenticated-json',
            'reddit_post': {'id': 'abc123'}, 'reddit_comments': [], 'reddit_json_comment_nodes': 0,
            'reddit_reply_count': 0, 'reddit_comment_count': 1, 'remaining_more_replies': 1,
            'reddit_continuation': state,
            'reddit_partial_failures': {'denialStatus': denial} if denial else {}}
    monkeypatch.setattr(module, '_worker', lambda *args: dict(data))
    row = Provider().extract([url], archive_full=True)[0]
    assert row['coverage'] == 'partial' and 'error' not in row
    assert row['reddit_post']['id'] == 'abc123' and row['reddit_comments'] == []
    assert row.get('reddit_continuation_token')
    assert (row.get('reddit_partial_failures') or {}).get('denialStatus') == denial
    public = Provider().extract([url])[0]
    assert not public.get('reddit_continuation_token') and public.get('error')
    if denial:
        assert public.get('error_code') == f'http_{denial}'
    data['reddit_post'] = {'id': 'different'}
    wrong = Provider().extract([url], archive_full=True)[0]
    assert wrong.get('error') and not wrong.get('reddit_continuation_token')
    if denial:
        data['reddit_post'] = {'id': 'abc123'}
        data.pop('reddit_continuation')
        data['reddit_partial_failures']['retryAfter'] = 120
        denied = Provider().extract([url], archive_full=True)[0]
        assert denied['coverage'] == 'partial'
        assert denied['reddit_partial_failures']['denialStatus'] == denial
        assert denied['reddit_partial_failures']['retryAfter'] == 120
        assert not denied.get('reddit_continuation_token')


def test_reddit_worker_budget_covers_bounded_ui_expansion(monkeypatch, tmp_path):
    lease = tmp_path / 'owned-tab-lease.txt'
    lease.touch()
    monkeypatch.setattr(module._tab_lease, 'create_lease', lambda: lease)
    monkeypatch.setattr(module._tab_lease, 'reap_lease', lambda _: True)
    seen = []
    def run(*args, **kwargs):
        seen.append(kwargs['timeout'])
        return types.SimpleNamespace(returncode=0, stdout='{}', stderr='')
    monkeypatch.setattr(module.subprocess, 'run', run)
    module._worker('extract', 'https://www.reddit.com/r/test/comments/abc123/')
    assert seen == [210]


def test_worker_timeout_reaps_only_its_recorded_tabs(monkeypatch, tmp_path):
    lease = tmp_path / 'web-tab-lease-test.txt'
    lease.touch()
    owned_id = 'A' * 32
    reaped = []
    monkeypatch.setattr(module._tab_lease, 'create_lease', lambda: lease)
    monkeypatch.setattr(module._tab_lease, 'reap_lease',
                        lambda path: reaped.append((path, path.read_text())) or True)

    def run(cmd, **kwargs):
        assert kwargs['env']['HERMES_WEB_TAB_LEASE'] == str(lease)
        lease.write_text(owned_id + '\n')  # Simulate worker's CDP ownership record.
        raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])

    import subprocess
    monkeypatch.setattr(module.subprocess, 'run', run)
    row = Provider().extract(['https://example.org/article'])[0]
    assert row['error_code'] == 'worker_timeout'
    assert reaped == [(lease, owned_id + '\n')]


def test_worker_success_also_reaps_lease(monkeypatch, tmp_path):
    lease = tmp_path / 'web-tab-lease-test.txt'
    lease.touch()
    reaped = []
    monkeypatch.setattr(module._tab_lease, 'create_lease', lambda: lease)
    monkeypatch.setattr(module._tab_lease, 'reap_lease', lambda path: reaped.append(path) or True)
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: types.SimpleNamespace(
        returncode=0, stdout=json.dumps({'content': 'Publisher body', 'title': 'Article',
                                         'final_url': 'https://example.org/article'}), stderr=''))
    assert Provider().extract(['https://example.org/article'])[0]['content'] == 'Publisher body'
    assert reaped == [lease]


def test_private_notice_only_after_actionable_empty_search(monkeypatch, tmp_path):
    import hermes_constants
    import sqlite3
    monkeypatch.setattr(hermes_constants, 'get_hermes_home', lambda: tmp_path)
    state = tmp_path / 'state'
    state.mkdir()
    marker = state / 'web-private-notices.enabled'
    db = state / 'web-human-action-outbox.sqlite'
    data = {'engine_status': {'google': 'challenge'}, 'challenge': True,
            'engine_human_action': {'google': 'captcha'}, 'results': []}
    monkeypatch.setattr(module, '_worker', lambda *args: data)
    provider = Provider()
    provider.search('private terms')
    assert not db.exists()
    marker.touch(mode=0o600)
    data['results'] = [{'title': 'ok', 'url': 'https://example.org/', 'engine': 'yandex'}]
    assert provider.search('private terms')['success']
    data.update(results=[], engine_human_action={})
    provider.search('private terms')
    assert not db.exists()
    data['engine_human_action'] = {'google': 'captcha'}
    provider.search('private terms')
    provider.search('private terms')
    assert db.is_file()
    with sqlite3.connect(db) as conn:
        assert conn.execute('select site,kind,generation from issues').fetchall() == [('www.google.com', 'captcha', 1)]
    assert b'private terms' not in db.read_bytes()
