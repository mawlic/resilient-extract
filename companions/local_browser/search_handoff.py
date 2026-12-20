"""One private, leased human handoff for a blocked Google/Yandex browser search."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

EXPIRY = 30 * 60
RESULT_TTL = 15 * 60
TARGET = re.compile(r'[0-9A-Fa-f]{32}\Z')
ENGINES = {'google': 'Google', 'yandex': 'Яндекс'}


def settings(home):
    p = Path(home) / 'state/web-search-handoff/config.json'
    try:
        if p.is_symlink() or p.parent.is_symlink() or p.parent.stat().st_mode & 0o077 or p.stat().st_mode & 0o077:
            return None
        data = json.loads(p.read_text())
        screen = urlsplit(data['screen'])
        if (screen.scheme != 'https' or not screen.hostname or not screen.hostname.endswith('.ts.net')
                or screen.username or screen.password or screen.port not in (443, None)
                or screen.path not in ('', '/') or screen.query or screen.fragment):
            return None
        if not re.fullmatch(r'matrix:![A-Za-z0-9_-]+:[A-Za-z0-9.-]+:\$[A-Za-z0-9_-]+', data['target']):
            return None
        return data
    except (OSError, ValueError, TypeError, KeyError):
        return None


def lease_state(home):
    """Use only the controller's holder and monotonic epoch, never viewer credentials."""
    try:
        d = json.loads((Path(home) / 'bot-desktop/lease.json').read_text())
        if d['holder'] in ('agent', 'human') and type(d['epoch']) is int and d['epoch'] >= 0:
            return d['holder'], d['epoch']
    except FileNotFoundError:
        return 'agent', 0
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return 'unknown', -1


def _hash(q):
    return hashlib.sha256(q.encode('utf-8')).hexdigest()


class Store:
    def __init__(self, home):
        self.path = Path(home) / 'state/web-search-handoff/queue.sqlite3'

    def connect(self):
        p = self.path
        p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if p.parent.is_symlink() or p.parent.stat().st_mode & 0o077:
            raise ValueError('unsafe handoff directory')
        fd = os.open(p, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        c = sqlite3.connect(p, timeout=1)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA secure_delete=ON')
        c.execute('''CREATE TABLE IF NOT EXISTS active (
            slot INTEGER PRIMARY KEY CHECK(slot=1), ident TEXT NOT NULL, engine TEXT NOT NULL, tab TEXT NOT NULL,
            query TEXT NOT NULL, until INTEGER NOT NULL, state TEXT NOT NULL, epoch INTEGER, task TEXT, event TEXT)''')
        c.execute('''CREATE TABLE IF NOT EXISTS recovered (
            digest TEXT PRIMARY KEY, expires INTEGER NOT NULL, rows TEXT NOT NULL)''')
        return c

    def stage(self, engine, tab, query, *, now=None):
        if engine not in ENGINES or not isinstance(tab, str) or not TARGET.fullmatch(tab) or not isinstance(query, str) or not (1 <= len(query) <= 600) or any(ord(x)<32 or ord(x)==127 for x in query):
            return False
        ts = int(time.time() if now is None else now)
        with closing(self.connect()) as c, c:
            result = c.execute('INSERT OR IGNORE INTO active VALUES (1,?,?,?,?,?,\'pending\',NULL,NULL,NULL)', (secrets.token_hex(12), engine, tab, query, ts + EXPIRY))
            return result.rowcount == 1

    def current(self):
        if not self.path.is_file():
            return None
        with closing(self.connect()) as c:
            r = c.execute('SELECT * FROM active WHERE slot=1').fetchone()
            return dict(r) if r else None

    def advance(self, row, state, *, epoch=None, task=None, event=None, clear_query=False):
        with closing(self.connect()) as c, c:
            cur = c.execute('''UPDATE active SET state=?, epoch=COALESCE(?,epoch), task=COALESCE(?,task),
                            event=COALESCE(?,event),query=CASE WHEN ? THEN '' ELSE query END WHERE ident=? AND state=?''',
                            (state, epoch, task, event, clear_query, row['ident'], row['state']))
            if cur.rowcount:
                fresh = c.execute('SELECT * FROM active WHERE ident=?', (row['ident'],)).fetchone()
                return dict(fresh)
        return None

    def delete(self, row):
        with closing(self.connect()) as c, c:
            c.execute('DELETE FROM active WHERE ident=? AND state=?', (row['ident'], row['state']))

    def set_recovered(self, row, rows, at):
        with closing(self.connect()) as c, c:
            cur = c.execute("UPDATE active SET state='complete_pending',query='' WHERE ident=? AND state='retrying'", (row['ident'],))
            if not cur.rowcount:
                return False
            c.execute('INSERT OR REPLACE INTO recovered VALUES (?,?,?)', (_hash(row['query']),int(at)+RESULT_TTL,json.dumps(rows)))
            return True

    def cached(self, query, now=None):
        if not self.path.is_file():
            return None
        now = int(time.time() if now is None else now)
        with closing(self.connect()) as c:
            r = c.execute('SELECT rows FROM recovered WHERE digest=? AND expires>?', (_hash(query),now)).fetchone()
            return json.loads(r[0]) if r else None

    def prune(self, now):
        if self.path.is_file():
            with closing(self.connect()) as c, c:
                c.execute('DELETE FROM recovered WHERE expires<=?', (int(now),))


def advance(store, *, now, lease, probe, focus, ticket, send, verify, retry, complete, close):
    """One scheduler tick. External effects have durable intent and are not resent on uncertainty."""
    row = store.current()
    stamp = now()
    if row is None:
        store.prune(stamp)
        return None
    holder, epoch = lease()
    if holder != 'agent':
        return None
    state, tab, engine = row['state'], row['tab'], row['engine']
    if state == 'complete_pending':
        if complete(row['task']) and lease() == ('agent',epoch) and close(tab):
            store.delete(row)
            return 'recovered'
        return None
    if stamp >= row['until']:
        if lease() == ('agent',epoch) and close(tab):
            store.delete(row)
            return 'expired'
        return None
    if state == 'pending':
        observation = probe(engine,tab)
        if observation in ('missing','other','same_engine'):
            if observation == 'missing' or (lease() == ('agent',epoch) and close(tab)):
                store.delete(row)
            return None
        if observation != 'captcha':
            return None
        if lease() != ('agent',epoch) or not focus(engine,tab):
            return None
        task = ticket(engine,row['ident'])
        if not task or lease() != ('agent',epoch) or probe(engine,tab) != 'captcha':
            return None
        row = store.advance(row,'sending',task=task,epoch=epoch)
        if row is None:
            return None
        # A timeout may already have sent. Never resend this intent automatically.
        try:
            event = send(engine,task)
        except (OSError, TimeoutError, ValueError, RuntimeError):
            return 'sending_unknown'
        if not event:
            return 'sending_unknown'
        row = store.advance(row,'verify',event=event)
        if row is None:
            return None
        state = 'verify'
    if state == 'verify':
        if verify(row['event']):
            store.advance(row,'waiting')
            return 'notified'
        return None
    if state != 'waiting' or epoch < row['epoch'] + 2:
        return None
    # Agent→human→agent requires two epoch changes. A one-minute dispatcher can miss both intermediate ticks.
    if probe(engine,tab) not in ('captcha','same_engine','missing') or lease() != ('agent',epoch):
        return None
    row = store.advance(row, 'retrying')
    if row is None:
        return None
    try:
        results = retry(engine,row['query'],epoch)
    except (TimeoutError, RuntimeError, OSError, ValueError):
        results = []
    if not results:
        store.advance(row,'not_recovered',clear_query=True)
        return 'not_recovered'
    if store.set_recovered(row,results,stamp):
        fresh = store.current()
        if complete(row['task']) and lease() == ('agent',epoch) and close(tab) and fresh is not None:
            store.delete(fresh)
        return 'recovered'
    return None
