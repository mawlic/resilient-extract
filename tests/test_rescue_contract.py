"""Standalone TDD contract suite, no network or pytest dependency."""
import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
sys.modules.setdefault('agent', types.ModuleType('agent'))
sys.modules.setdefault('agent.web_search_provider', types.ModuleType('agent.web_search_provider'))
setattr(sys.modules['agent.web_search_provider'], 'WebSearchProvider', type('WebSearchProvider', (), {}))
spec = importlib.util.spec_from_file_location('resilient_contract', root / 'provider.py')
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
Provider = module.ResilientExtractProvider
URL = 'https://www.reddit.com/r/programming/comments/abc123/story/'


class Backend:
    def __init__(self, name, row, calls):
        self.name, self.row, self.calls = name, row, calls

    async def extract(self, urls, **_kwargs):
        self.calls.append(self.name)
        return [{'url': urls[0], **self.row}]


class RescueContract(unittest.TestCase):
    def run_route(self, first, second, url=URL, preferred=False):
        calls = []
        local = Backend('local-browser', first if preferred else second, calls)
        firecrawl = Backend('firecrawl', second if preferred else first, calls)
        route = Provider(primary_provider=firecrawl, secondary_provider=local,
                         secondary_backend='local-browser',
                         prefer_secondary_domains=['reddit.com', 'example.org'] if preferred else [],
                         max_browser_fallbacks_per_call=0)
        return route, asyncio.run(route.extract([url]))[0], calls

    def test_composite_owns_rescue_contract(self):
        self.assertIs(Provider.owns_extract_rescue, True)

    def test_signed_in_reddit_route_is_not_served_from_stale_disk_cache(self):
        route = Provider(max_browser_fallbacks_per_call=0)
        self.assertTrue(route.requires_authenticated_origin(URL))
        self.assertTrue(route.requires_authenticated_origin('https://www.reddit.com/r/programming/'))
        self.assertFalse(route.requires_authenticated_origin('https://www.reddit.com.evil.test/r/programming/'))
        self.assertFalse(route.requires_authenticated_origin('https://example.org/story/'))

    def test_reddit_all_failed_heading_is_not_full(self):
        heading = {'title': 'Story', 'content': 'Story\nComments Section\nFailed to load comments'}
        route, result, calls = self.run_route(heading, heading)
        self.assertEqual(calls, ['local-browser'])
        self.assertNotEqual(result['coverage'], 'full')
        self.assertIn('error', result)
        self.assertEqual(result['attempted_backends'], ['local-browser'])

    def test_deleted_reply_and_more_replies_control_are_not_substantive(self):
        shell = {'url': URL, 'title': 'Story',
                 'content': 'Comments Section\nu/reader\n[deleted]\n8 more replies'}
        self.assertEqual(Provider._reddit_coverage(shell), 'missing')

    def test_bare_author_deleted_placeholder_is_not_a_reply(self):
        shell = {'url': URL, 'title': 'Story',
                 'content': 'Comments Section\nNew_Comfortable7240\n•\n14h ago\n\n[deleted]\nReply\nShare'}
        self.assertEqual(Provider._reddit_coverage(shell), 'missing')

    def test_reddit_identifiable_reply_stays_partial_without_proven_total(self):
        reply = {'title': 'Story', 'content': 'Story\nComments Section\nu/reader\nA detailed reply about the article'}
        _route, result, calls = self.run_route({'content': '', 'error': 'SCRAPE_ALL_ENGINES_FAILED'}, reply)
        self.assertEqual(calls, ['local-browser'])
        self.assertEqual(result['coverage'], 'partial')
        self.assertTrue(result['partial'])
        self.assertNotIn('error', result)

    def test_browser_verified_empty_ui_is_full_even_when_reddit_counter_is_one(self):
        row={'url':URL,'backend_used':'local-browser','title':'One hidden comment',
             'content':'One hidden comment\nComments Section','coverage':'full',
             'metadata':{'authenticated':True,'sourceURL':URL},
             'reddit_source':'authenticated-json','reddit_reply_count':0,
             'reddit_comment_count':1,'reddit_json_comment_nodes':0,
             'reddit_ui_comment_nodes':0,'reddit_ui_card_count':0,
             'reddit_ui_certified':True,'reddit_ui_remaining_controls':0,
             'reddit_ui_pending_loaders':0,'reddit_ui_missing_bodies':0,
             'remaining_more_replies':0}
        self.assertEqual(Provider._reddit_coverage(row),'full')
        self.assertEqual(Provider._reddit_coverage({**row,'reddit_ui_certified':False}),'missing')

    def test_structured_authenticated_zero_without_literal_zero_heading_is_full(self):
        row={'url':URL,'backend_used':'local-browser','title':'Zero thread',
             'content':'Zero thread\nComments Section','coverage':'full',
             'metadata':{'authenticated':True,'sourceURL':URL},
             'reddit_source':'authenticated-json','reddit_reply_count':0,
             'reddit_comment_count':0,'reddit_json_comment_nodes':0,
             'reddit_ui_comment_nodes':0,'reddit_ui_remaining_controls':0,
             'remaining_more_replies':0}
        self.assertEqual(Provider._reddit_coverage(row),'full')

    def test_authenticated_corroborated_zero_is_full_not_failed(self):
        zero = {'title': 'Story', 'content': 'Story\n0 Comments\nComments Section',
                'reddit_reply_count': 0, 'reddit_comment_count': 0, 'coverage': 'full',
                'reddit_ui_certified': True, 'reddit_ui_comment_nodes': 0,
                'reddit_ui_card_count': 0, 'reddit_json_comment_nodes': 0,
                'metadata': {'authenticated': True, 'sourceURL': URL}}
        _route, result, calls = self.run_route({'content': '', 'error': 'unused'}, zero)
        self.assertEqual(calls, ['local-browser'])
        self.assertEqual(result['coverage'], 'full')
        self.assertNotIn('error', result)

    def test_hidden_reply_count_is_partial(self):
        reply = {'title': 'Story', 'content': 'Story\nComments Section\nu/reader\nA detailed reply about the article',
                 'reddit_reply_count': 1, 'reddit_comment_count': 5, 'coverage': 'full'}
        _route, result, _calls = self.run_route({'content': '', 'error': 'unused'}, reply)
        self.assertEqual(result['coverage'], 'partial')
        self.assertTrue(result['partial'])

    def test_live_worker_reply_shape_is_full_when_dom_count_matches(self):
        reply = {'title': 'r/programming',
                 'content': 'Story\nComments Section\nUpbeatFix7299\n•\n17h ago\n\nAn identifiable detailed reply about the article',
                 'reddit_reply_count': 1, 'reddit_comment_count': 1, 'coverage': 'full'}
        _route, result, calls = self.run_route(reply, {'content': '', 'error': 'unused'}, preferred=True)
        self.assertEqual(calls, ['local-browser'])
        self.assertEqual(result['coverage'], 'full')
        self.assertNotIn('error', result)

    def test_certified_authenticated_suffix_can_lack_comments_heading(self):
        suffix = {'url': URL, 'backend_used': 'local-browser', 'title': 'Story',
                  'content': 'The last readable sentence of a long comment.',
                  'content_offset': 75000, 'content_total_chars': 81930,
                  'metadata': {'authenticated': True, 'sourceURL': URL},
                  'reddit_reply_count': 488, 'reddit_ui_comment_nodes': 487,
                  'reddit_ui_certified': True, 'coverage': 'full'}
        self.assertEqual(Provider._reddit_coverage(suffix), 'full')
        self.assertIsNone(Provider._fallback_reason(suffix))
        self.assertEqual(Provider._reddit_coverage({**suffix, 'content_offset': 0}), 'missing')
        self.assertEqual(Provider._reddit_coverage({**suffix, 'metadata': {}}), 'missing')

    def test_certified_rendered_cards_are_full_despite_larger_displayed_counter(self):
        reply = {'title': 'Story', 'content': 'Story\nComments Section\nu/reader\nA complete visible comment body',
                 'reddit_reply_count': 1, 'reddit_comment_count': 525,
                 'reddit_ui_comment_nodes': 2, 'reddit_ui_certified': True,
                 'reddit_json_comment_nodes': 2, 'reddit_source': 'authenticated-json',
                 'coverage': 'full', 'remaining_more_replies': 0}
        _route, result, calls = self.run_route(reply, {'content': '', 'error': 'unused'}, preferred=True)
        self.assertEqual(calls, ['local-browser'])
        self.assertEqual(result['reddit_comment_count'], 525)
        self.assertEqual(result['reddit_ui_comment_nodes'], 2)
        self.assertEqual(result['coverage'], 'full')

    def test_uncertified_ui_remains_partial_even_when_counter_matches_replies(self):
        reply = {'title': 'Story', 'content': 'Comments Section\nu/reader\nA complete visible comment body',
                 'reddit_reply_count': 1, 'reddit_comment_count': 1,
                 'reddit_ui_comment_nodes': 1, 'reddit_ui_certified': False,
                 'reddit_ui_pending_loaders': 1, 'coverage': 'full'}
        _route, result, _calls = self.run_route(reply, {'content': '', 'error': 'unused'}, preferred=True)
        self.assertEqual(result['coverage'], 'partial')

    def test_certified_all_tombstone_ui_is_not_missing_comment_content(self):
        result = {'url': URL, 'backend_used': 'local-browser', 'title': 'Story',
                  'content': 'Story\nComments Section', 'reddit_reply_count': 0,
                  'reddit_comment_count': 525, 'reddit_json_comment_nodes': 2,
                  'reddit_tombstone_count': 2, 'reddit_ui_comment_nodes': 2,
                  'reddit_ui_certified': True, 'coverage': 'full'}
        self.assertEqual(Provider._reddit_coverage(result), 'full')

    def test_local_bare_author_timestamp_reply_is_partial_without_total(self):
        reply = {'title': 'r/programming',
                 'content': 'Story\nComments Section\nNew_Comfortable7240\n•\n14h ago\n\nThis is a detailed answer about the article, with evidence.'}
        _route, result, calls = self.run_route({'content': '', 'error': 'unused'}, reply)
        self.assertEqual(calls, ['local-browser'])
        self.assertEqual(result['coverage'], 'partial')
        self.assertTrue(result['partial'])
        self.assertNotIn('error', result)

    def test_nonreddit_substantive_article_is_full_after_existing_validation(self):
        _route, result, calls = self.run_route({'title': 'Publisher story', 'content': 'Substantive publisher article body'},
                                               {'content': '', 'error': 'unused'},
                                               url='https://example.org/article')
        self.assertEqual(calls, ['firecrawl'])
        self.assertEqual(result['coverage'], 'full')

    def test_direct_reddit_partial_emits_final_outcome_without_url_path(self):
        reply = {'title': 'Story',
                 'content': 'Story\nComments Section\nUpbeatFix7299\n•\n17h ago\n\nAn identifiable detailed reply',
                 'reddit_reply_count': 1, 'reddit_comment_count': 5, 'coverage': 'full'}
        with self.assertLogs(module.logger, level='INFO') as captured:
            _route, result, calls = self.run_route(reply, {'content': '', 'error': 'unused'}, preferred=True)
        self.assertEqual(calls, ['local-browser'])
        self.assertEqual(result['coverage'], 'partial')
        record = next(row for row in captured.output if 'Resilient extract final outcome=' in row)
        self.assertIn('outcome=partial primary=local-browser backend=local-browser coverage=partial', record)
        self.assertIn('host=www.reddit.com', record)
        self.assertNotIn('/comments/abc123/', record)

    def test_local_first_cdp_and_worker_errors_fall_back_to_firecrawl(self):
        for failure in ('cdp_unavailable', 'worker_error', 'Extraction backend failed (RuntimeError)'):
            with self.subTest(failure=failure):
                _route, result, calls = self.run_route({'content': '', 'error': f'Local browser extract failed: {failure}'},
                                                       {'content': 'Firecrawl recovered article text'},
                                                       'https://example.org/article', preferred=True)
                self.assertEqual(calls, ['local-browser', 'firecrawl'])
                self.assertEqual(result['attempted_backends'], calls)
                self.assertEqual(result['backend_used'], 'firecrawl')
                self.assertIn(result['coverage'], ('unverified', 'full'))

    def test_local_first_policy_denial_is_terminal(self):
        for status in (401, 403):
            with self.subTest(status=status):
                _route, result, calls = self.run_route({'content': '', 'error': f'Browser HTTP {status}'},
                                                       {'content': 'Firecrawl should not bypass the denial'},
                                                       'https://example.org/account', preferred=True)
                self.assertEqual(calls, ['local-browser'])
                self.assertEqual(result['error'], f'Browser HTTP {status}')
                self.assertEqual(result['coverage'], 'blocked')
                self.assertEqual(result['attempted_backends'], calls)


if __name__ == '__main__':
    unittest.main()
