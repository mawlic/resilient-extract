"""Offline regression checks using the Hermes checkout on PYTHONPATH."""
import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('reddit_local_provider', Path(__file__).resolve().parents[1] / 'provider.py')
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
URL = 'https://www.reddit.com/r/programming/comments/abc123/story/'


class RedditContract(unittest.TestCase):
    def test_web_extract_and_archive_both_preserve_long_public_reddit_thread(self):
        body = 'Story\n\n' + 'A' * 44000 + '\nComments Section\nu/reader\nReadable reply'
        payload = {'url': URL, 'final_url': URL, 'title': 'Story', 'content': body,
                   'reddit_reply_count': 1, 'reddit_comment_count': 1, 'coverage': 'full', 'partial': False}
        with patch.object(module, '_worker', return_value=payload):
            regular = module.LocalBrowserProvider().extract([URL])[0]
            archived = module.LocalBrowserProvider().extract([URL], archive_full=True)[0]
        self.assertFalse(regular.get('partial'))
        self.assertEqual(regular['coverage'], 'full')
        self.assertEqual(regular['content'], body)
        self.assertEqual(archived['coverage'], 'full')
        self.assertEqual(archived['content'], body)

    def test_archive_full_exposes_structured_ids_without_leaking_them_to_web_extract(self):
        payload = {'url': URL, 'final_url': URL, 'title': 'Story',
                   'content': 'Story\nComments Section\nu/reader\nA real reply',
                   'reddit_reply_count': 1, 'reddit_comment_count': 1,
                   'coverage': 'full', 'partial': False,
                   'reddit_post': {'id': 'abc123', 'body': 'Full post'},
                   'reddit_comments': [{'id': 'one', 'body': 'A real reply'}]}
        with patch.object(module, '_worker', return_value=payload):
            regular = module.LocalBrowserProvider().extract([URL])[0]
            archived = module.LocalBrowserProvider().extract([URL], archive_full=True)[0]
        self.assertNotIn('reddit_comments', regular)
        self.assertNotIn('reddit_post', regular)
        self.assertEqual(archived['reddit_post']['body'], 'Full post')
        self.assertEqual(archived['reddit_comments'][0]['id'], 'one')

    def test_archive_full_accepts_all_deleted_comment_nodes_without_inventing_replies(self):
        payload = {'url': URL, 'final_url': URL, 'title': 'Story',
                   'content': 'Story\nComments Section', 'reddit_reply_count': 0,
                   'reddit_comment_count': 1, 'reddit_json_comment_nodes': 1,
                   'reddit_tombstone_count': 1,
                   'reddit_source': 'authenticated-json',
                   'reddit_post': {'id': 'abc123', 'title': 'Story', 'body': '', 'state': 'active'},
                   'reddit_comments': [{'id': 'one', 'state': 'deleted', 'body': ''}],
                   'coverage': 'full', 'partial': False}
        with patch.object(module, '_worker', return_value=payload):
            result = module.LocalBrowserProvider().extract([URL], archive_full=True)[0]
        self.assertEqual(result['coverage'], 'full')
        self.assertEqual(result['reddit_comments'][0]['state'], 'deleted')
        self.assertEqual(result['reddit_tombstone_count'], 1)
        self.assertNotIn('error', result)

    def test_heading_only_worker_payload_is_rejected(self):
        payload = {'url': URL, 'final_url': URL, 'title': 'Story',
                   'content': 'Story\nComments Section\nFailed to load comments', 'coverage': 'full'}
        with patch.object(module, '_worker', return_value=payload):
            result = module.LocalBrowserProvider().extract([URL])[0]
        self.assertIn('error', result)
        self.assertEqual(result['content'], '')

    def test_reddit_zero_requires_worker_corroboration_and_preserves_full_coverage(self):
        payload = {'url': URL, 'final_url': URL, 'title': 'Story',
                   'content': 'Story\n0 Comments\nComments Section', 'reddit_reply_count': 0,
                   'reddit_comment_count': 0, 'coverage': 'full', 'partial': False}
        with patch.object(module, '_worker', return_value=payload):
            result = module.LocalBrowserProvider().extract([URL])[0]
        self.assertEqual(result['coverage'], 'full')
        self.assertEqual(result['reddit_reply_count'], 0)
        self.assertNotIn('error', result)

    def test_reddit_hidden_replies_remain_partial(self):
        payload = {'url': URL, 'final_url': URL, 'title': 'Story',
                   'content': 'Story\nComments Section\nu/reader\nA detailed reply about the article',
                   'reddit_reply_count': 1, 'reddit_comment_count': 3,
                   'remaining_more_replies': 2, 'expanded_replies_controls': 8,
                   'coverage': 'partial', 'partial': True}
        with patch.object(module, '_worker', return_value=payload):
            result = module.LocalBrowserProvider().extract([URL])[0]
        self.assertEqual(result['coverage'], 'partial')
        self.assertEqual(result['remaining_more_replies'], 2)
        self.assertIn('A detailed reply', result['content'])

    def test_reddit_count_gap_without_controls_is_not_called_text_truncation(self):
        payload = {'url': URL, 'final_url': URL, 'title': 'Story',
                   'content': 'Story\nComments Section\nu/reader\nA detailed reply about the article',
                   'reddit_reply_count': 1, 'reddit_comment_count': 3,
                   'remaining_more_replies': 0, 'coverage': 'partial', 'partial': True}
        with patch.object(module, '_worker', return_value=payload):
            result = module.LocalBrowserProvider().extract([URL])[0]
        self.assertEqual(result['coverage'], 'partial')
        self.assertNotIn('text was truncated', result['content'])

    def test_reddit_partial_exposes_bounded_failure_counts(self):
        payload = {'url': URL, 'final_url': URL, 'title': 'Story',
                   'content': 'Story\nComments Section\nu/reader\nA reply',
                   'reddit_reply_count': 1, 'reddit_comment_count': 3,
                   'reddit_partial_failures': {'statusOrType': 1},
                   'reddit_partial_missing_cursors': 2,
                   'remaining_more_replies': 1, 'coverage': 'partial', 'partial': True}
        with patch.object(module, '_worker', return_value=payload):
            result = module.LocalBrowserProvider().extract([URL])[0]
        self.assertEqual(result['reddit_partial_failures'], {'statusOrType': 1})
        self.assertEqual(result['reddit_partial_missing_cursors'], 2)

    def test_certified_ui_census_crosses_direct_provider_with_displayed_counter_separate(self):
        payload = {'url': URL, 'final_url': URL, 'title': 'Story',
                   'content': 'Story\nComments Section\nu/reader\nA detailed reply',
                   'reddit_reply_count': 1, 'reddit_comment_count': 525,
                   'reddit_json_comment_nodes': 2, 'reddit_ui_comment_nodes': 2,
                   'reddit_ui_certified': True, 'reddit_ui_missing_bodies': 0,
                   'reddit_ui_card_count': 3, 'reddit_ui_placeholder_cards': 1,
                   'reddit_partial_requests': 4,
                   'reddit_ui_remaining_controls': 0, 'reddit_ui_pending_loaders': 0,
                   'reddit_json_unresolved': 3, 'remaining_more_replies': 0,
                   'reddit_ui_expanded': 12,
                   'reddit_source': 'authenticated-json', 'coverage': 'full', 'partial': False}
        with patch.object(module, '_worker', return_value=payload):
            result = module.LocalBrowserProvider().extract([URL])[0]
        self.assertEqual(result['reddit_comment_count'], 525)
        self.assertEqual(result['reddit_ui_comment_nodes'], 2)
        self.assertEqual(result['reddit_ui_card_count'], 3)
        self.assertEqual(result['reddit_ui_placeholder_cards'], 1)
        self.assertEqual(result['reddit_partial_requests'], 4)
        self.assertEqual(result['reddit_json_unresolved'], 3)
        self.assertEqual(result['reddit_ui_expanded'], 12)
        self.assertTrue(result['reddit_ui_certified'])
        self.assertEqual(result['coverage'], 'full')

    # Durable cross-run resume (owner's archive checkpoint) through the private adapter kwarg.
    STATE = {'route': '/svc/shreddit/more-comments/r/programming/t3_abc123', 'queue': [], 'visited': [],
             'comments': [], 'missingCursors': [], 'jsonPending': ['m1'], 'knownIds': ['one']}

    def test_resume_state_reaches_the_worker_only_for_a_single_reddit_thread(self):
        payload = {'url': URL, 'final_url': URL, 'title': 'Story', 'content': 'Story\nComments Section\nu/reader\nA reply',
                   'reddit_reply_count': 1, 'reddit_comment_count': 1, 'coverage': 'full', 'partial': False}
        with patch.object(module, '_worker', return_value=payload) as worker:
            result = module.LocalBrowserProvider().extract([URL], archive_full=True, resume_state=dict(self.STATE))[0]
        worker.assert_called_once_with('extract', URL, self.STATE, None, None, module._reddit_binding())
        self.assertNotIn('error', result)
        self.assertNotIn('resume_state', result)
        self.assertNotIn('_checkpoint_state', result)

    def test_cursor_post_budget_reaches_the_worker_only_for_archive_reads(self):
        payload = {'url': URL, 'final_url': URL, 'title': 'Story', 'content': 'Story\nComments Section\nu/reader\nA reply',
                   'reddit_reply_count': 1, 'reddit_comment_count': 1, 'coverage': 'full', 'partial': False}
        with patch.object(module, '_worker', return_value=payload) as worker:
            module.LocalBrowserProvider().extract([URL], archive_full=True, max_cursor_requests=40)
            worker.assert_called_once_with('extract', URL, None, None, 40, module._reddit_binding())
            worker.reset_mock()
            # Not a public-tool knob: it needs archive_full, one Reddit URL and a bounded integer.
            for kwargs in ({'max_cursor_requests': 40}, {'archive_full': True, 'max_cursor_requests': -1},
                           {'archive_full': True, 'max_cursor_requests': 1001},
                           {'archive_full': True, 'max_cursor_requests': '40'}):
                result = module.LocalBrowserProvider().extract([URL], **kwargs)[0]
                self.assertEqual(result['error_code'], 'invalid_continuation')
            result = module.LocalBrowserProvider().extract([URL, URL], archive_full=True, max_cursor_requests=40)[0]
            self.assertEqual(result['error_code'], 'invalid_continuation')
            worker.assert_not_called()

    def test_invalid_resume_state_is_refused_before_any_worker_call(self):
        bad = [dict(self.STATE, route='https://evil.example/more'),
               dict(self.STATE, route='/svc/shreddit/more-comments/r/x/t3_abc123/extra'),
               {**self.STATE, 'queue': 'not-a-list'}]
        with patch.object(module, '_worker', return_value={}) as worker:
            for state in bad:
                result = module.LocalBrowserProvider().extract([URL], archive_full=True, resume_state=state)[0]
                self.assertEqual(result['error_code'], 'invalid_continuation')
            # Not combinable with the in-process token, the text offset, or several URLs.
            for kwargs in ({'resume_state': dict(self.STATE), 'continuation_token': 'x' * 40},
                           {'resume_state': dict(self.STATE), 'content_offset': 0}):
                result = module.LocalBrowserProvider().extract([URL], **kwargs)[0]
                self.assertEqual(result['error_code'], 'invalid_continuation')
            result = module.LocalBrowserProvider().extract([URL, URL], resume_state=dict(self.STATE))[0]
            self.assertEqual(result['error_code'], 'invalid_continuation')
        worker.assert_not_called()

    def test_continuation_state_accessor_returns_a_detached_copy_bound_to_the_url(self):
        provider = module.LocalBrowserProvider()
        token = module._remember_reddit_continuation(URL, dict(self.STATE, sessionFingerprint='f' * 64))
        state = provider.reddit_continuation_state(token, URL)
        self.assertEqual(state['jsonPending'], ['m1'])
        state['queue'].append('mutated')
        self.assertEqual(module._get_reddit_continuation(token, URL)['queue'], [])
        self.assertIsNone(provider.reddit_continuation_state(token, URL + 'other/'))
        self.assertIsNone(provider.reddit_continuation_state('unknown', URL))
        self.assertIsNone(provider.reddit_continuation_state(None, URL))
        self.assertNotIn(token, json.dumps(state))

    def test_refused_queue_is_checkpointable_by_the_archive_but_not_resumable_by_the_public_tool(self):
        state = dict(self.STATE, queue=[{'src': 'https://www.reddit.com/svc/shreddit/more-comments/r/programming/t3_abc123?x=1', 'cursor': 'c'}])
        payload = {'url': URL, 'final_url': URL, 'title': 'Story', 'content': 'Story\nComments Section\nu/reader\nA reply',
                   'reddit_reply_count': 1, 'reddit_comment_count': 3, 'coverage': 'partial', 'partial': True,
                   'reddit_source': 'authenticated-json', 'reddit_json_comment_nodes': 1, 'remaining_more_replies': 1,
                   'reddit_partial_failures': {'statusOrType': 1, 'responseStatus': 403, 'denialStatus': 403},
                   'reddit_continuation': state}
        fresh = lambda *args, **kwargs: json.loads(json.dumps(payload))
        with patch.object(module, '_worker', side_effect=fresh):
            public = module.LocalBrowserProvider().extract([URL])[0]
            archived = module.LocalBrowserProvider().extract([URL], archive_full=True)[0]
        self.assertNotIn('reddit_continuation_token', public)
        self.assertEqual(public['reddit_partial_failures']['denialStatus'], 403)
        token = archived['reddit_continuation_token']
        state_copy = module.LocalBrowserProvider().reddit_continuation_state(token, URL)
        self.assertEqual([p['cursor'] for p in state_copy['queue']], ['c'])
        # An ordinary unfinished (not refused) queue stays resumable for the public tool.
        payload['reddit_partial_failures'] = {}
        with patch.object(module, '_worker', side_effect=fresh):
            public = module.LocalBrowserProvider().extract([URL])[0]
        self.assertIn('reddit_continuation_token', public)


if __name__ == '__main__':
    unittest.main()
