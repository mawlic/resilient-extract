"""Standalone regression checks; run with python -m unittest discover -s tests -p test_reddit_contract.py."""
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.modules.setdefault('agent', types.ModuleType('agent'))
sys.modules.setdefault('agent.web_search_provider', types.ModuleType('agent.web_search_provider'))
setattr(sys.modules['agent.web_search_provider'], 'WebSearchProvider', type('WebSearchProvider', (), {}))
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


if __name__ == '__main__':
    unittest.main()
