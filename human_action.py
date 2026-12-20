"""Durable, profile-scoped outbox for local-browser interventions.

Extraction only enqueues; a separate no-agent cron creates the ticket and
notifies Matrix. No credentials, page text or URL query is stored.
"""
from __future__ import annotations
import ipaddress
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

KINDS = frozenset({"captcha", "login_required", "verification_required", "auth_unavailable"})


def safe_action_url(value: str) -> tuple[str, str] | None:
    """A public HTTPS hostname and link without credentials/query/fragment."""
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower().rstrip(".").encode("idna").decode("ascii")
        if parsed.scheme != "https" or not host or parsed.username or parsed.password:
            return None
        if parsed.port not in (None, 443) or host == "localhost" or host.endswith((".local", ".internal")):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            pass
        # Paths may carry opaque invitations, magic-login tokens or account IDs
        # even without a suspicious segment name. Only the public origin leaves
        # this host; the user can reproduce the page in the shared browser.
        return host, f"https://{host}/"
    except (ValueError, UnicodeError):
        return None


def private_notices(home: Path) -> bool:
    """Explicit, profile-local opt-in for notifications without screen sharing."""
    flag = home / "state/web-private-notices.enabled"
    try:
        return (not flag.parent.is_symlink() and not flag.is_symlink()
                and flag.is_file() and not (flag.stat().st_mode & 0o077))
    except OSError:
        return False


class HumanActionOutbox:
    """One active issue per hostname/kind; atomic enqueue across processes."""
    def __init__(self, path: Path, kanban_path: Path) -> None:
        self.path = Path(path)
        self.kanban_path = Path(kanban_path)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if not self.path.is_file():
                raise ValueError("outbox is not a regular file")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        db = sqlite3.connect(str(self.path), timeout=0.5)
        db.execute("PRAGMA busy_timeout=500")
        db.execute("""CREATE TABLE IF NOT EXISTS issues (
            site TEXT NOT NULL, kind TEXT NOT NULL, generation INTEGER NOT NULL,
            url TEXT NOT NULL, status TEXT NOT NULL, task_id TEXT, message_id TEXT,
            updated_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT, PRIMARY KEY(site, kind))""")
        return db

    def _task_done(self, task_id: str | None) -> bool:
        if not task_id or not self.kanban_path.is_file():
            return False
        try:
            with closing(sqlite3.connect(self.kanban_path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                row = db.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            return bool(row and row[0] in {"done", "archived"})
        except sqlite3.Error:
            return False

    def enqueue(self, url: str, kind: str) -> bool:
        """Bounded local write; False also means a duplicate or rejected URL."""
        if kind not in KINDS or (safe := safe_action_url(url)) is None:
            return False
        site, clean_url = safe
        with closing(self._connect()) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT generation,status,task_id FROM issues WHERE site=? AND kind=?",
                                 (site, kind)).fetchone()
                if row:
                    generation, status, task_id = row
                    if status != "sent" or not self._task_done(task_id):
                        return False
                    db.execute("""UPDATE issues SET generation=?,url=?,status='pending',task_id=NULL,
                                message_id=NULL,updated_at=?,attempts=0,last_error=NULL
                                WHERE site=? AND kind=?""",
                               (generation + 1, clean_url, int(time.time()), site, kind))
                else:
                    db.execute("""INSERT INTO issues(site,kind,generation,url,status,updated_at)
                                VALUES(?,?,1,?,'pending',?)""",
                               (site, kind, clean_url, int(time.time())))
        return True

    def has_active_ticket(self, url: str, kind: str) -> bool:
        """Read back a durable site/kind issue after enqueue or deduplication."""
        if kind not in KINDS or (safe := safe_action_url(url)) is None or not self.path.is_file():
            return False
        site, _ = safe
        with closing(self._connect()) as db:
            row = db.execute("SELECT status FROM issues WHERE site=? AND kind=?",
                             (site, kind)).fetchone()
        return bool(row and row[0] in {"pending", "task_created", "verify_pending", "sent"})

    def due(self, limit: int = 8) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute("""SELECT site,kind,generation,url,status,task_id,message_id,attempts
                               FROM issues WHERE status!='sent' AND kind!='auth_unavailable' ORDER BY updated_at LIMIT ?""",
                              (max(1, min(limit, 20)),)).fetchall()
        keys = ("site", "kind", "generation", "url", "status", "task_id", "message_id", "attempts")
        return [dict(zip(keys, row)) for row in rows]

    def transition(self, site: str, kind: str, generation: int, status: str, *,
                   task_id: str | None = None, message_id: str | None = None) -> bool:
        if status not in {"task_created", "verify_pending", "sent"}:
            raise ValueError("invalid outbox transition")
        with closing(self._connect()) as db:
            with db:
                cursor = db.execute("""UPDATE issues SET status=?, task_id=COALESCE(?,task_id),
                                  message_id=COALESCE(?,message_id),updated_at=?,last_error=NULL
                                  WHERE site=? AND kind=? AND generation=? AND status!='sent'""",
                                  (status, task_id, message_id, int(time.time()), site, kind, generation))
                return cursor.rowcount == 1

    def record_failure(self, site: str, kind: str, generation: int, code: str) -> None:
        safe_code = re.sub(r"[^a-z0-9_]", "", code.lower())[:40] or "unknown"
        with closing(self._connect()) as db:
            with db:
                db.execute("""UPDATE issues SET attempts=attempts+1,last_error=?,updated_at=?
                             WHERE site=? AND kind=? AND generation=? AND status!='sent'""",
                           (safe_code, int(time.time()), site, kind, generation))
