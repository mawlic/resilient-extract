import importlib.util
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('handoff_impl', Path(__file__).resolve().parents[1] / 'search_handoff.py')
assert spec is not None and spec.loader is not None
handoff = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handoff)


class HandoffTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.store = handoff.Store(self.home)
        self.epoch = ('agent', 9)
        self.target = 'A' * 32
        self.events = []
        self.clock = 100

    def deps(self, **overrides):
        def log(name, result=None):
            return lambda *v: (self.events.append((name, v)), result)[1]
        d = dict(now=lambda: self.clock, lease=lambda: self.epoch,
                 probe=log('probe', 'captcha'), focus=log('focus', True),
                 ticket=log('ticket', 't_id'), send=log('send', '$encrypted'),
                 verify=log('verify', True), retry=log('retry', [{'url': 'https://example.org/', 'title': 'Result'}]),
                 complete=log('complete', True), close=log('close', True))
        return d | overrides

    def stage(self):
        return self.store.stage('google', self.target, 'private exact query', now=self.clock)

    def tick(self, **overrides):
        return handoff.advance(self.store, **self.deps(**overrides))

    def test_only_one_live_issue_and_one_send(self):
        self.assertTrue(self.stage())
        self.assertFalse(self.store.stage('yandex', 'B'*32, 'sibling query', now=self.clock))
        self.tick()
        self.tick()
        self.assertEqual(self.store.current()['state'], 'waiting')
        self.assertEqual([x[0] for x in self.events].count('send'), 1)
        self.assertNotIn('private exact query', repr([x for x in self.events if x[0] in ('ticket','send')]))

    def test_hand_back_retries_original_query_once_and_closes_only_on_success(self):
        self.stage()
        self.tick()
        self.epoch = ('human', 10)
        self.tick()
        self.assertFalse(any(x[0]=='retry' for x in self.events))
        self.epoch = ('agent', 11)
        self.tick(probe=lambda *args: 'same_engine')
        self.tick()
        self.assertIsNone(self.store.current())
        self.assertEqual([args for name,args in self.events if name=='retry'], [('google','private exact query',11)])
        self.assertTrue(any(x[0]=='complete' for x in self.events))
        self.assertEqual(self.store.cached('private exact query', now=self.clock)[0]['title'], 'Result')

    def test_tab_closed_or_challenge_gone_before_send_is_silent(self):
        self.stage()
        self.tick(probe=lambda *args: 'missing')
        self.assertFalse(any(x[0] in ('ticket','send') for x in self.events))
        self.assertIsNone(self.store.current())

    def test_failed_retry_never_closes_ticket_and_is_not_replayed(self):
        self.stage()
        self.tick()
        self.epoch = ('agent', 11)
        self.tick(retry=lambda *v: self.events.append(('failed',v)) or [])
        self.epoch = ('agent', 13)
        self.tick(retry=lambda *v: self.events.append(('failed',v)) or [])
        self.assertEqual([x[0] for x in self.events].count('failed'), 1)
        self.assertFalse(any(x[0]=='complete' for x in self.events))

    def test_unknown_send_is_not_replayed(self):
        self.stage()
        def unknown(*args):
            self.events.append(('send', args))
            raise TimeoutError()
        self.tick(send=unknown)
        self.tick(send=unknown)
        self.assertEqual(self.store.current()['state'], 'sending')
        self.assertEqual([x[0] for x in self.events].count('send'), 1)

    def test_expiry_never_touches_desktop_while_human_holds_it(self):
        self.stage()
        self.clock += handoff.EXPIRY + 1
        self.epoch = ('human', 10)
        self.tick()
        self.assertEqual(self.events, [])
        self.epoch = ('agent', 11)
        self.tick()
        self.assertEqual(self.events, [('close', (self.target,))])
        self.assertIsNone(self.store.current())
