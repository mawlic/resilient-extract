"""Local persistent Chromium web provider; every call owns and closes a tab."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import importlib.util
import json
import logging
import os
import shutil
import re
import secrets
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse, unquote
from urllib.request import urlopen

from agent.web_search_provider import WebSearchProvider

logger = logging.getLogger(__name__)
_NODE = os.environ.get("LOCAL_BROWSER_NODE") or shutil.which("node") or "node"
_SCRIPT = str(Path(__file__).with_name("browser_worker.js"))
_SHELL_ERROR_REASONS = ("empty_document", "context_changed", "frame_detached", "dom_script_failure",
                        "cdp_protocol_failure", "document_load_failure", "document_evaluation_failure",
                        "unclassified_shell_error")
_lease_spec = importlib.util.spec_from_file_location("local_browser_tab_lease", Path(__file__).with_name("web_tab_lease.py"))
if _lease_spec is None or _lease_spec.loader is None:
    raise RuntimeError("Local browser tab ownership module unavailable")
_tab_lease = importlib.util.module_from_spec(_lease_spec)
_lease_spec.loader.exec_module(_tab_lease)
_handoff_spec = importlib.util.spec_from_file_location('local_browser_search_handoff', Path(__file__).with_name('search_handoff.py'))
if _handoff_spec is None or _handoff_spec.loader is None:
    raise RuntimeError('Local browser search handoff module unavailable')
_handoff = importlib.util.module_from_spec(_handoff_spec)
_handoff_spec.loader.exec_module(_handoff)
_CHALLENGES = ("just a moment", "checking your browser", "verify you are human", "you've been blocked", "подтвердите, что запросы отправляли вы")
# Signed-in cursor state is process-local only: never disk cache, logs, tool
# response, URL, command-line argument, or shared browser-independent context.
_REDDIT_CONTINUATIONS: dict[tuple[Path, str, str], tuple[float, str, dict]] = {}
_REDDIT_CONTINUATION_LOCK = threading.Lock()
# Shared across search, extraction and all concurrent composite-provider calls
# in this gateway process. Per-request semaphores do not cap batch-wide CDP fan-out.
_BROWSER_WORKER_SLOTS = threading.BoundedSemaphore(2)


def _reddit_binding() -> tuple[Path, str]:
    from hermes_constants import get_hermes_home
    return get_hermes_home(), _tab_lease.cdp_port()


def _reddit_binding_matches(binding: tuple[Path, str]) -> bool:
    try:
        return _reddit_binding() == binding
    except (ImportError, OSError, ValueError):
        return False


def _remember_reddit_continuation(url: str, state: dict, binding: tuple[Path, str] | None = None) -> str:
    binding = binding or _reddit_binding()
    token = secrets.token_urlsafe(24)
    with _REDDIT_CONTINUATION_LOCK:
        now = time.monotonic()
        for key, (created, _, _) in list(_REDDIT_CONTINUATIONS.items()):
            if now - created > 1200:
                del _REDDIT_CONTINUATIONS[key]
        if len(_REDDIT_CONTINUATIONS) >= 8:
            oldest = min(_REDDIT_CONTINUATIONS, key=lambda key: _REDDIT_CONTINUATIONS[key][0])
            del _REDDIT_CONTINUATIONS[oldest]
        _REDDIT_CONTINUATIONS[(*binding, token)] = (now, url, state)
    return token


def _get_reddit_continuation(token: str, url: str, binding: tuple[Path, str] | None = None) -> dict | None:
    binding = binding or _reddit_binding()
    with _REDDIT_CONTINUATION_LOCK:
        saved = _REDDIT_CONTINUATIONS.get((*binding, token))
        return saved[2] if saved and saved[1] == url and time.monotonic() - saved[0] <= 1200 else None


def _copy_reddit_continuation(token: str, url: str) -> dict | None:
    """Detached copy for the owner's archive adapter to checkpoint an unfinished queue.

    Private to the archive adapter; the state never enters a tool result."""
    state = _get_reddit_continuation(token, url)
    return json.loads(json.dumps(state)) if isinstance(state, dict) else None


def _public_cloud_docs(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname
    return (parsed.scheme == 'https' and
            host in {'cloud.google.com', 'docs.cloud.google.com'} and
            parsed.netloc.lower() in {host, f'{host}:443'})


def _attestation_site(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return None
    if _public_cloud_docs(url):
        return None
    host = unquote(parsed.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
    if any(host == root or host.endswith("." + root) for root in ("google.com", "google.ru")):
        return "google"
    if any(host == root or host.endswith("." + root) for root in ("yandex.ru", "yandex.kz", "ya.ru")):
        return "yandex"
    return None


def _protected_site(url: str) -> str | None:
    site = _attestation_site(url)
    if site:
        return site
    parsed = urlparse(url)
    host = unquote(parsed.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
    if parsed.scheme in {"http", "https"}:
        if host in {"reddit.com", "www.reddit.com"}:
            return "reddit"
        for name, roots in (("google", ("google.com", "google.ru")),
                            ("yandex", ("yandex.ru", "yandex.kz", "ya.ru")),
                            ("ozon", ("ozon.ru",))):
            if any(host == root or host.endswith("." + root) for root in roots):
                return name
    return None


def _public_url(url: str) -> bool:
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if p.scheme not in {"http", "https"} or not host or p.username or p.password:
        return False
    if host == "localhost" or host.endswith((".local", ".localhost", ".internal")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host


def _x_post_identity(url: str) -> tuple[str, str] | None:
    parsed = urlparse(url)
    match = re.fullmatch(r"/([^/]+)/status/(\d+)/?", parsed.path, re.I)
    if (parsed.scheme == "https" and parsed.hostname in
            {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} and
            not parsed.query and match):
        return match.group(1).lower(), match.group(2)
    return None


X_SIGNED_IN_NOTE = "signed-in view: every reply visible to this account was read to the end of the thread"
X_LOGIN_GATE_NOTE = "further conversation requires login and was not read"


def _x_discussion_note(cards: list, displayed, note: str) -> str:
    return (f"[Hermes: browser-visible X discussion: {len(cards) - 1} ID-backed replies; "
            f"displayed reply counter: {displayed if displayed is not None else 'unknown'} "
            f"(not an accessible-reply count); {note}.]")


def _x_census_verified(url: str, data: dict, content: str) -> bool:
    identity = _x_post_identity(url)
    cards = data.get("x_ui_cards")
    gated = data.get("x_login_gated_omitted_conversation") is True
    signed_in = data.get("x_signed_in") is True
    # Logged out, the login gate bounds what the page can show. Signed in, completeness is the
    # worker's own bottom-stable census with no reply-revealing control left. Exactly one holds.
    if (not identity or data.get("x_ui_certified") is not True or gated == signed_in or
            not isinstance(cards, list) or not cards or
            data.get("x_ui_post_id") != identity[1] or
            type(data.get("x_ui_reply_count")) is not int or
            data["x_ui_reply_count"] != len(cards) - 1 or
            data.get("x_ui_remaining_controls") or data.get("x_ui_unseen_hidden_cards")):
        return False
    seen = set()
    segmented = type(data.get("content_offset")) is int and type(data.get("content_total_chars")) is int
    parts = [str(data.get("title") or "")]
    for index, card in enumerate(cards):
        if not isinstance(card, dict):
            return False
        author, post_id, body = card.get("author"), card.get("id"), card.get("body")
        if (not isinstance(author, str) or not re.fullmatch(r"[\w-]+", author) or
                not isinstance(post_id, str) or not post_id.isdecimal() or post_id in seen or
                not isinstance(body, str) or not body.strip() or
                (not segmented and (body not in content or
                                    f"https://x.com/{author}/status/{post_id}" not in content))):
            return False
        if index == 0 and (author.lower(), post_id) != identity:
            return False
        parts.append(f"{'Reply' if index else 'Post'} https://x.com/{author}/status/{post_id}\n@{author}\n{body}")
        seen.add(post_id)
    if segmented:
        displayed = data.get("x_displayed_replies")
        parts.append(_x_discussion_note(cards, displayed, X_LOGIN_GATE_NOTE if gated else X_SIGNED_IN_NOTE))
        text = "\n\n".join(parts)
        start = data["content_offset"]
        return (0 <= start < len(text) and data["content_total_chars"] == len(text) and
                text[start:start + len(content)] == content and
                data.get("content_snapshot") == hashlib.sha256(text.encode("utf-8")).hexdigest())
    return True


def _organic_url(url: str) -> bool:
    if not _public_url(url):
        return False
    p = urlparse(url)
    host = (p.hostname or "").lower()
    path = p.path.lower()
    if host.startswith(("yabs.yandex.", "an.yandex.")):
        return False
    if (host in {"yandex.ru", "yandex.kz", "yandex.com"} or host.endswith((".yandex.ru", ".yandex.kz", ".yandex.com"))) and path.startswith(("/an/", "/clck/", "/search/")):
        return False
    if (host in {"google.com", "google.ru"} or host.endswith((".google.com", ".google.ru"))) and path.startswith(("/aclk", "/url", "/goto", "/search")):
        return False
    return True


def _worker_env(lease_path: Path) -> dict[str, str]:
    from hermes_constants import get_hermes_home
    from terminal_backends.local import served_profile_child_env
    child_env = served_profile_child_env(target_home=get_hermes_home(), inherit_credentials=False)
    # Credential scrubbing alone does not strip launch-profile browser settings.
    for key in list(child_env):
        if key.startswith(("HERMES_OZON_", "HERMES_BROWSER_")):
            del child_env[key]
    for key in ("HERMES_BROWSER_ACCOUNT_EMAIL", "HERMES_BROWSER_FAKE_IP_RANGES",
                "HERMES_BROWSER_SEARCH_ENGINES"):
        value = _tab_lease.browser_setting(key)
        if value:
            child_env[key] = value
    module = _tab_lease.browser_setting("HERMES_PLAYWRIGHT_MODULE")
    if module and Path(module).is_absolute():
        child_env["HERMES_PLAYWRIGHT_MODULE"] = module
    else:
        child_env.pop("HERMES_PLAYWRIGHT_MODULE", None)
    port = _tab_lease.cdp_port()
    if lease_path.parent != _tab_lease.lease_directory(port=port):
        raise ValueError("Browser lease does not belong to this profile and port")
    child_env["HERMES_LOCAL_BROWSER_CDP_PORT"] = port
    child_env["HERMES_WEB_TAB_LEASE"] = str(lease_path)
    # Pass only the collector's non-secret counter destination, never arbitrary
    # file paths or the rest of the parent credential environment.
    child_env.pop("HERMES_REDDIT_METER_FILE", None)
    meter = None if _tab_lease.isolated_profile() else os.environ.get("HERMES_REDDIT_METER_FILE")
    if meter:
        try:
            candidate = Path(meter)
            root = (Path.home() / ".hermes/reddit-archive/request-metrics").resolve()
            st = candidate.stat()
            if (candidate.resolve().parent == root and candidate.name.startswith("run-")
                    and candidate.suffix == ".jsonl" and not candidate.is_symlink()
                    and candidate.is_file() and st.st_uid == os.getuid() and not st.st_mode & 0o077):
                child_env["HERMES_REDDIT_METER_FILE"] = str(candidate.resolve())
        except (OSError, ValueError):
            pass
    return child_env


def _wait_for_cdp() -> bool:
    """Bounded readiness wait after the persistent Chromium process disconnects."""
    port = _tab_lease.cdp_port()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            with urlopen(f'http://127.0.0.1:{port}/json/version', timeout=1) as response:
                payload = json.load(response)
            if str(payload.get('webSocketDebuggerUrl') or '').startswith(f'ws://127.0.0.1:{port}/'):
                return True
        except (OSError, ValueError, AttributeError):
            pass
        time.sleep(min(0.75, max(0, deadline - time.monotonic())))
    return False


def _worker(action: str, value: str, resume: dict | None = None,
            content_offset: int | None = None, max_requests: int | None = None,
            binding: tuple[Path, str] | None = None) -> dict:
    with _BROWSER_WORKER_SLOTS:
        if binding is not None and not _reddit_binding_matches(binding):
            return {"error": "Reddit browser changed while queued", "error_code": "invalid_continuation"}
        return _run_worker(action, value, resume, content_offset, max_requests, binding=binding)


def _run_worker(action: str, value: str, resume: dict | None = None,
                content_offset: int | None = None, max_requests: int | None = None, *,
                expected_epoch: int | None = None, binding: tuple[Path, str] | None = None) -> dict:
    from hermes_constants import get_hermes_home
    home = Path(get_hermes_home())
    lease_state = _handoff.lease_state(home)
    config = _handoff.settings(home)
    if (config or expected_epoch is not None) and (lease_state[0] != 'agent' or
            (expected_epoch is not None and lease_state[1] != expected_epoch)):
        return {'error': 'Bot Screen is under human control', 'error_code': 'human_has_control'}
    # The Node worker closes its own pages in finally, but subprocess.run can
    # kill it on timeout. Keep the exact target IDs in a private durable lease
    # so the parent (or the no-agent janitor) can still close only those tabs.
    try:
        lease_path = _tab_lease.create_lease()
    except (OSError, ImportError, ValueError) as exc:
        logger.warning("Local browser tab lease unavailable: %s", type(exc).__name__)
        return {"error": "Local browser tab ownership unavailable", "error_code": "tab_ownership_unavailable"}
    try:
        payload = ({"resume": resume, "contentOffset": content_offset, "maxRequests": max_requests}
                   if content_offset is not None or max_requests is not None else resume)
        marker = ([] if action in ('inspect-search-tab','retry-search') else
                  ["options"] if content_offset is not None or max_requests is not None
                  else ["resume"] if resume is not None else [])
        child_env = _worker_env(lease_path)
        if binding is not None and (child_env.get("HERMES_HOME") != str(binding[0]) or
                                    child_env.get("HERMES_LOCAL_BROWSER_CDP_PORT") != binding[1] or
                                    not _reddit_binding_matches(binding)):
            return {"error": "Reddit worker binding mismatch", "error_code": "invalid_continuation"}
        child_env.pop('HERMES_SEARCH_HANDOFF', None)
        if action == 'search' and config:
            child_env['HERMES_SEARCH_HANDOFF'] = '1'
        proc = subprocess.run([_NODE, _SCRIPT, action, value] + marker,
                              input=json.dumps(payload) if payload is not None else None,
                              capture_output=True, text=True,
                              timeout=(210 if action == "extract" and urlparse(value).hostname in {"reddit.com", "www.reddit.com"}
                                       # A signed-in X thread is read to its end (loaders pressed, list walked);
                                       # X renders slowly in a background tab, so allow the 45 s census plus navigation.
                                       else 110 if action == "extract" and _x_post_identity(value)
                                       else 80 if action == "extract" and _attestation_site(value)
                                       else 60 if action == "extract" else 85),
                              env=child_env)
        if proc.returncode:
            logger.warning("Local browser %s exit=%d", action, proc.returncode)
            try:
                payload = json.loads(proc.stdout[:8000000])
                worker_error = str(payload.get("error") or "")
                code = str(payload.get("error_code") or "")
                stage = payload.get("error_stage")
                detail = payload.get("error_reason")
            except (AttributeError, ValueError):
                worker_error, code, stage, detail = "", "", None, None
            if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
                reason = code
            elif "ERR_HTTP_RESPONSE_CODE_FAILURE" in worker_error:
                reason = "HTTP response code failure (status unavailable)"
                code = "navigation_error"
            else:
                reason = "worker exited unexpectedly"
                code = "worker_error"
            result = {"error": f"Local browser {action} failed: {reason}", "error_code": code,
                      **({"error_stage": stage} if stage in ("cdp_attach", "cdp_target_closed", "reddit_shell") else {}),
                      **({"error_reason": detail} if stage == "reddit_shell" and detail in _SHELL_ERROR_REASONS else {})}
        else:
            result = json.loads(proc.stdout[:8000000])
            candidate = result.pop('handoff', None)
            if action == 'search' and config and not result.get('results') and isinstance(candidate, dict):
                result['human_action_pending'] = _stage_search_handoff(home, value, candidate, lease_path, lease_state)
    except (OSError, ImportError, subprocess.TimeoutExpired, ValueError) as exc:
        codes = {subprocess.TimeoutExpired: "worker_timeout", json.JSONDecodeError: "worker_protocol_error"}
        code = next((value for kind, value in codes.items() if isinstance(exc, kind)), "worker_spawn_error")
        logger.warning("Local browser %s failed: %s", action, code)
        result = {"error": f"Local browser {action} failed: {code}", "error_code": code}
    finally:
        reaped = _tab_lease.reap_lease(lease_path)
        if not reaped:
            logger.warning("Local browser owned tab cleanup deferred to janitor (lease %s)", lease_path.name)
    if not reaped and action == "extract" and _attestation_site(value):
        return {"error": "Local browser pending tab cleanup", "error_code": "tab_ownership_unavailable"}
    return result


def _stage_search_handoff(home, query, candidate, lease_path, epoch):
    """Transfer only a target recorded by this worker before its normal cleanup."""
    try:
        target = candidate.get('target')
        if (target not in _tab_lease._recorded_ids(lease_path) or epoch[0] != 'agent'
                or _handoff.lease_state(home) != epoch):
            return False
        return _handoff.Store(home).stage(candidate.get('engine'), target, query)
    except Exception as exc:
        logger.warning('Search handoff was not staged: %s',type(exc).__name__)
        return False


def _enqueue_auth_failure(url: str, kind: str, *, notice_only: bool = False) -> None:
    """Record a verified auth-path failure when local-browser is selected directly."""
    if kind not in {"captcha", "login_required", "verification_required", "auth_unavailable"}:
        return
    try:
        from hermes_cli.config import load_config
        from hermes_constants import get_hermes_home
        sibling = Path(__file__).resolve().parents[1] / "resilient_extract" / "human_action.py"
        spec = importlib.util.spec_from_file_location("resilient_web_human_action", sibling)
        if spec is None or spec.loader is None:
            return
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        home = Path(get_hermes_home())
        if not module.private_notices(home):
            if notice_only:
                return
            raw = ((load_config().get("web") or {}).get("resilient_extract") or {})
            if not raw.get("human_action_target") or not raw.get("human_action_novnc_url"):
                return
        module.HumanActionOutbox(home / "state" / "web-human-action-outbox.sqlite",
                                 home / "kanban.db").enqueue(url, kind)
    except Exception as exc:
        logger.warning("Extract auth outbox enqueue failed: %s", type(exc).__name__)


class LocalBrowserProvider(WebSearchProvider):
    def requires_authenticated_origin(self, url: str) -> bool:
        """Core's cache/spill guard also covers changing public X discussions.

        X does not require a login for its visible subset; this hook prevents
        a prior snapshot being presented as the current browser-visible census.
        """
        return _protected_site(url) is not None or _x_post_identity(url) is not None

    @property
    def name(self) -> str:
        return "local-browser"

    def description(self) -> str:
        return "Search and extract through the local persistent Chromium session, with a separate tab per call"

    def is_available(self) -> bool:
        return Path(_NODE).is_file() and Path(_SCRIPT).is_file()

    def supports_search(self) -> bool:
        return True

    def supports_extract(self) -> bool:
        return True

    def search(self, query: str, limit: int = 5) -> dict:
        if not query or len(query) > 600 or any(ord(c) < 32 or ord(c) == 127 for c in query):
            return {"success": False, "error": "Invalid search query"}
        from hermes_constants import get_hermes_home
        home = Path(get_hermes_home())
        cached = None
        if _handoff.settings(home):
            try:
                cached = _handoff.Store(home).cached(query)
            except Exception as exc:
                logger.warning('Search handoff cache unavailable: %s', type(exc).__name__)
        data = {'results': cached, 'recovered_after_handoff': True} if cached else _worker("search", query)
        if data.get("error_code") == "cdp_unavailable" and _wait_for_cdp():
            data = _worker("search", query)  # one fresh-worker attempt after Chromium returns
        statuses = data.get("engine_status") or {}
        if not isinstance(statuses, dict):
            statuses = {}
        auth_recovery = [engine for engine in ("yandex", "google")
                         if statuses.get(engine) in {"login_required", "verification_required"}]
        search_meta: dict[str, object] = {"engine_status": statuses}
        if data.get("searched_query"):
            search_meta["searched_query"] = data["searched_query"]
        if auth_recovery:
            search_meta["auth_recovery_required"] = auth_recovery
        if data.get("error"):
            return {"success": False, "error": str(data["error"]), "data": search_meta}
        results = []
        seen = set()
        russian = any('\u0400' <= c <= '\u04ff' for c in query)
        priority = ("yandex", "google") if russian else ("google", "yandex")
        rows = data.get("results", [])
        for item in sorted(rows, key=lambda row: priority.index(row.get("engine")) if row.get("engine") in priority else len(priority)):
            url = str(item.get("url") or "")
            title = str(item.get("title") or "").strip()
            if _organic_url(url) and title and url not in seen:
                seen.add(url)
                results.append({"url": url, "title": title, "description": str(item.get("snippet") or ""), "engine": item.get("engine") or data.get("source") or "unknown", "position": len(results) + 1})
            if len(results) >= max(1, min(int(limit), 10)):
                break
        if results:
            payload: dict[str, object] = {"web": results}
            if data.get("searched_query"):
                payload["searched_query"] = data["searched_query"]
            if data.get("engine_status"):
                payload["engine_status"] = data["engine_status"]
            if auth_recovery:
                payload["auth_recovery_required"] = auth_recovery
            if data.get('recovered_after_handoff'):
                payload['recovered_after_handoff'] = True
            return {"success": True, "data": payload}
        # No query, retained target, or screen URL in notification-only mode.
        if not _handoff.settings(home):
            actions = data.get('engine_human_action') or {}
            for engine in priority:
                status = statuses.get(engine)
                if (status == 'challenge' and isinstance(actions, dict)
                        and actions.get(engine) == 'captcha'):
                    kind = 'captcha'
                elif status in ('login_required', 'verification_required'):
                    kind = str(status)
                else:
                    continue
                origin = 'https://yandex.kz/' if engine == 'yandex' else 'https://www.google.com/'
                _enqueue_auth_failure(origin, kind, notice_only=True)
                break
        if data.get('human_action_pending') is True:
            search_meta['human_action_pending'] = True
        if data.get("challenge") and not auth_recovery:
            return {"success": False, "error": "Search browser challenge", "data": search_meta}
        if auth_recovery:
            return {"success": False, "error": "Search browser sign-in required; recover account, then retry the original query",
                    "data": search_meta}
        error = ("No matching search results" if statuses and all(s == "no-match" for s in statuses.values())
                 else "Local browser search returned no usable results")
        return {"success": False, "error": error, "data": search_meta}

    async def search_async(self, query: str, limit: int = 5) -> dict:
        return await asyncio.to_thread(self.search, query, limit)

    def reddit_continuation_state(self, token: str, url: str) -> dict | None:
        """Cursor state behind a continuation token this process issued for ``url`` (or None)."""
        return _copy_reddit_continuation(token, url) if isinstance(token, str) else None

    def extract(self, urls: list[str], **kwargs) -> list[dict]:
        result = []
        continuation_token = kwargs.get("continuation_token")
        content_offset = kwargs.get("content_offset")
        # A durable resume state comes only from the owner's archive adapter (its private
        # checkpoint file), never from the public tool schema. It carries no CSRF or cookies:
        # the worker re-captures CSRF through a genuine same-thread UI click.
        resume_state = kwargs.get("resume_state")
        # Private archive-only budget: how many of the page's own cursor POSTs one call may make.
        max_cursor = kwargs.get("max_cursor_requests")
        if max_cursor is not None and (type(max_cursor) is not int or not 0 <= max_cursor <= 1000
                                       or len(urls) != 1 or not kwargs.get("archive_full")
                                       or urlparse(urls[0]).hostname not in {"reddit.com", "www.reddit.com"}):
            return [{"url": url, "title": "", "content": "", "backend_used": self.name,
                     "error": "Invalid Reddit cursor request budget", "error_code": "invalid_continuation"} for url in urls]
        if resume_state is not None and (len(urls) != 1 or not isinstance(resume_state, dict)
                or continuation_token is not None or content_offset is not None
                or urlparse(urls[0]).hostname not in {"reddit.com", "www.reddit.com"}
                or not isinstance(resume_state.get("route"), str)
                or not re.fullmatch(r"/svc/shreddit/more-comments/r/[a-z0-9_]+/t3_[a-z0-9]+",
                                    resume_state["route"], re.I)
                or not isinstance(resume_state.get("queue"), list) or len(resume_state["queue"]) > 100000
                or any(not isinstance(resume_state.get(key, []), list)
                       for key in ("visited", "comments", "missingCursors", "jsonPending", "knownIds"))):
            return [{"url": url, "title": "", "content": "", "backend_used": self.name,
                     "error": "Invalid Reddit resume state", "error_code": "invalid_continuation"} for url in urls]
        if content_offset is not None and (type(content_offset) is not int or content_offset < 0):
            return [{"url": url, "title": "", "content": "", "backend_used": self.name,
                     "error": "Invalid Reddit text offset", "error_code": "invalid_continuation"} for url in urls]
        if continuation_token is not None and (len(urls) != 1 or
                not isinstance(continuation_token, str) or
                not re.fullmatch(r"[A-Za-z0-9_-]{32,64}", continuation_token) or
                urlparse(urls[0]).hostname not in {"reddit.com", "www.reddit.com"}):
            return [{"url": url, "title": "", "content": "", "backend_used": self.name,
                     "error": "Reddit continuation token is expired or does not match this exact URL",
                     "error_code": "invalid_continuation"} for url in urls]
        for url in urls:
            if not _public_url(url):
                result.append({"url": url, "title": "", "content": "", "error": "Local browser refused non-public URL"})
                continue
            if urlparse(url).hostname in {'cloud.google.com', 'docs.cloud.google.com'} and not _public_cloud_docs(url):
                result.append({"url": url, "title": "", "content": "", "backend_used": self.name,
                               "error": "Public documentation requires canonical HTTPS origin"})
                continue
            if _protected_site(url) == "ozon":
                # Ozon's signed-in route is the owned CDP tab in resilient-extract.
                # This generic worker has no account attestation for Ozon.
                _enqueue_auth_failure(url, "auth_unavailable")
                result.append({"url": url, "title": "", "content": "", "backend_used": self.name,
                               "error": "Signed-in Ozon extraction requires resilient-extract",
                               "error_code": "auth_unverified"})
                continue
            binding = None
            if urlparse(url).hostname in {"reddit.com", "www.reddit.com"}:
                # Resolve once before looking up private state. Never re-key it to
                # a browser that appeared during the queue wait or extraction.
                try:
                    binding = _reddit_binding()
                    resume = (_get_reddit_continuation(continuation_token, url, binding)
                              if continuation_token else resume_state)
                    if continuation_token and resume is None:
                        raise ValueError("Invalid continuation")
                    data = _worker("extract", url, resume, content_offset, max_cursor, binding)
                except (ImportError, OSError, ValueError):
                    result.append({"url": url, "title": "", "content": "", "backend_used": self.name,
                                   "error": "Reddit continuation or browser binding unavailable",
                                   "error_code": "invalid_continuation"})
                    continue
            else:
                data = (_worker("extract", url, None, content_offset) if content_offset is not None else
                        _worker("extract", url))
            cursor_state = data.pop("reddit_continuation", None)
            next_continuation_token = None
            site = _attestation_site(url)
            publisher = data.get("resolved_url")
            if publisher is not None:
                from utils.url_safety import is_safe_url, sensitive_query_param_name
                source = urlparse(url)
                valid = (site == "google" and source.hostname == "news.google.com" and
                         source.path.startswith("/rss/articles/") and data.get("authenticated") is True and
                         isinstance(publisher, str) and len(publisher) <= 2048 and
                         urlparse(publisher).scheme == "https" and _public_url(publisher) and
                         _protected_site(publisher) is None and
                         sensitive_query_param_name(publisher) is None and is_safe_url(publisher))
                if valid:
                    result.append({"url": url, "title": "", "content": "", "backend_used": self.name,
                                   "error": "Google News publisher URL resolved; article not yet extracted",
                                   "error_code": "publisher_handoff", "resolved_url": publisher})
                else:
                    result.append({"url": url, "title": "", "content": "", "backend_used": self.name,
                                   "error": "Unverified publisher redirect", "error_code": "auth_unverified"})
                continue
            if site and data.get("error_code") == "auth_unverified" and not data.get("human_action"):
                # One fresh-tab recheck avoids a human ticket for a transient
                # account-control render failure. Never retry a typed login/CAPTCHA.
                data = _worker("extract", url)
            title = str(data.get("title") or "")
            content = str(data.get("content") or "")
            final_url = str(data.get("final_url") or url)
            # Worker output is untrusted at this boundary: a public request
            # cannot authorize a protected redirect, even if it claims auth.
            candidate_urls = (final_url, data.get("url"),
                              (data.get("metadata") or {}).get("sourceURL")
                              if isinstance(data.get("metadata"), dict) else None)
            if _x_post_identity(url) and _x_post_identity(final_url) != _x_post_identity(url):
                result.append({"url": url, "title": "", "content": "", "error":
                               "X post redirected outside requested status",
                               "error_code": "navigation_error", "backend_used": self.name})
                continue
            if (_public_cloud_docs(url) and any(not _public_cloud_docs(candidate)
                    for candidate in candidate_urls if isinstance(candidate, str))):
                result.append({"url": url, "title": "", "content": "", "error":
                               "Public documentation redirected outside documentation origins",
                               "error_code": "auth_unverified", "backend_used": self.name})
                continue
            if any(_protected_site(candidate) and _protected_site(candidate) != _protected_site(url)
                   for candidate in candidate_urls if isinstance(candidate, str)):
                result.append({"url": url, "title": "", "content": "", "error":
                               "Local browser redirected to unverified account origin",
                               "error_code": "auth_unverified", "backend_used": self.name})
                continue
            challenge = any(marker in (title + " " + content[:1000]).lower() for marker in _CHALLENGES)
            error = str(data.get("error") or "")
            error_code = data.get("error_code")
            if site and data.get("authenticated") is not True and not error:
                error = "Local browser signed-in account not verified"
                error_code = "auth_unverified"
            if site and data.get("authenticated") is True and _attestation_site(final_url) != site:
                error = "Local browser redirected outside verified account family"
                error_code = "auth_unverified"
            if not _public_url(final_url):
                error = "Local browser refused non-public redirect"
            if continuation_token:
                original_thread = re.match(r"^/r/([a-z0-9_]+)/comments/([a-z0-9]+)", urlparse(url).path, re.I)
                final_thread = re.match(r"^/r/([a-z0-9_]+)/comments/([a-z0-9]+)", urlparse(final_url).path, re.I)
                if (urlparse(final_url).hostname not in {"reddit.com", "www.reddit.com"} or
                        not original_thread or not final_thread or
                        tuple(part.lower() for part in original_thread.groups()) !=
                        tuple(part.lower() for part in final_thread.groups())):
                    error = "Reddit continuation redirected outside requested thread"
                    error_code = "invalid_continuation"
            if challenge:
                error = "Local browser received challenge page"
            if not error and not content.strip():
                if (site == "google" and urlparse(url).hostname == "news.google.com" and
                        re.fullmatch(r"/rss/articles/[^/]+/?", urlparse(url).path)):
                    error = "Google News publisher redirect unresolved"
                    error_code = "news_unresolved"
                else:
                    error = "Local browser returned empty content"
            if not error and urlparse(url).hostname in {"reddit.com", "www.reddit.com"} and "/comments/" in urlparse(url).path.lower():
                reply_count = data.get("reddit_reply_count")
                comment_count = data.get("reddit_comment_count")
                zero = (reply_count == 0 and type(comment_count) is int and
                        comment_count >= 0 and not data.get("remaining_more_replies") and
                        ((comment_count == 0 and re.search(r"(?im)^\s*0\s+comments\b", content)) or
                         (data.get("authenticated") is True and
                          data.get("reddit_source") == "authenticated-json" and
                          data.get("reddit_json_comment_nodes") == 0 and
                          data.get("reddit_ui_comment_nodes") == 0 and
                          data.get("reddit_ui_remaining_controls") == 0 and
                          (comment_count == 0 or data.get("reddit_ui_certified") is True) and
                          data.get("coverage") == "full")))
                replies = (type(reply_count) is int and reply_count > 0 and
                           re.search(r"(?im)^\s*u/[a-z0-9_-]{2,30}\b", content))
                tombstones = (data.get("reddit_source") == "authenticated-json" and
                              type(reply_count) is int and reply_count == 0 and
                              type(data.get("reddit_json_comment_nodes")) is int and
                              data["reddit_json_comment_nodes"] > 0 and
                              isinstance(data.get("reddit_comments"), list) and
                              len(data["reddit_comments"]) == data["reddit_json_comment_nodes"] and
                              all(row.get("state") in {"deleted", "removed"} for row in data["reddit_comments"]))
                # A verified unfinished thread is useful to the archive even before
                # the first readable reply. This does not certify zero or expose a
                # checkpoint to the public extractor on a refusal.
                failures = data.get("reddit_partial_failures")
                denial = failures.get("denialStatus") if isinstance(failures, dict) else None
                denied = type(denial) is int and denial in (401, 403, 429)
                archive_prefix = False
                if (kwargs.get("archive_full") and data.get("coverage") == "partial" and data.get("partial") is True and
                    data.get("authenticated") is True and data.get("reddit_source") == "authenticated-json" and
                    isinstance(data.get("reddit_post"), dict) and isinstance(data.get("reddit_comments"), list)):
                    pattern = r"^/r/([a-z0-9_]+)/comments/([a-z0-9]+)(?:/|$)"
                    requested = re.match(pattern, urlparse(url).path.lower())
                    current = re.match(pattern, urlparse(final_url).path.lower())
                    pending = bool(requested and isinstance(cursor_state, dict) and
                        cursor_state.get("route") == f"/svc/shreddit/more-comments/r/{requested[1]}/t3_{requested[2]}" and
                        any(isinstance(cursor_state.get(k), list) and cursor_state[k] for k in ("queue", "jsonPending")))
                    archive_prefix = bool(requested and current and requested.groups() == current.groups() and
                        urlparse(final_url).hostname in ("reddit.com", "www.reddit.com") and
                        data["reddit_post"].get("id") == requested[2] and
                        (pending or (denied and cursor_state is None)))
                if not (zero or replies or tombstones or archive_prefix or
                        (type(data.get("content_offset")) is int and data["content_offset"] > 0 and
                         data.get("authenticated") is True and
                         data.get("reddit_source") in {"authenticated-json", "authenticated-ui"} and
                         type(reply_count) is int and reply_count > 0 and content.strip())):
                    if denied and data.get("authenticated") is True:
                        error = f"Reddit request refused (HTTP {denial})"
                        error_code = f"http_{denial}"
                    else:
                        error = "Reddit thread has no identifiable reply bodies or corroborated zero comments"
            if not error and continuation_token and data.get("reddit_source") not in {"authenticated-json", "authenticated-ui"}:
                error = "Reddit continuation lost authenticated thread evidence"
                error_code = "invalid_continuation"
            if error:
                human_action = None if _public_cloud_docs(url) else data.get("human_action")
                if site and human_action in {"captcha", "login_required", "verification_required"}:
                    _enqueue_auth_failure(url, human_action)
                result.append({"url": url, "title": "", "content": "", "error": error, "backend_used": self.name,
                               **({"error_code": error_code} if isinstance(error_code, str) and
                                  re.fullmatch(r"[a-z][a-z0-9_]{0,63}", error_code) else {}),
                               **({"error_stage": data["error_stage"]} if
                                  data.get("error_stage") in ("cdp_attach", "cdp_target_closed", "reddit_shell") else {}),
                               **({"error_reason": data["error_reason"]} if data.get("error_stage") == "reddit_shell" and
                                  data.get("error_reason") in _SHELL_ERROR_REASONS else {}),
                               **({"human_action": human_action} if human_action in {"captcha", "login_required", "verification_required"} else {})})
            else:
                if binding is not None and not _reddit_binding_matches(binding):
                    result.append({"url": url, "title": "", "content": "", "backend_used": self.name,
                                   "error": "Reddit browser changed during extraction",
                                   "error_code": "invalid_continuation"})
                    continue
                if continuation_token and binding is not None:
                    with _REDDIT_CONTINUATION_LOCK:
                        _REDDIT_CONTINUATIONS.pop((*binding, continuation_token), None)
                if (isinstance(cursor_state, dict) and data.get("partial") is True and
                        urlparse(url).hostname in {"reddit.com", "www.reddit.com"} and
                        "/comments/" in urlparse(url).path.lower() and
                        data.get("reddit_source") in {"authenticated-json", "authenticated-ui"}):
                    # A refused queue is only of use to the owner's archive adapter (which
                    # checkpoints it for the next run); the public tool gets no token to
                    # resume a denied thread with.
                    failures = data.get("reddit_partial_failures")
                    refused = isinstance(failures, dict) and failures.get("denialStatus") in (401, 403, 429)
                    if not refused or kwargs.get("archive_full"):
                        next_continuation_token = _remember_reddit_continuation(url, cursor_state, binding)
                reddit_url = urlparse(url).hostname in {"reddit.com", "www.reddit.com"}
                max_chars = (1000000 if reddit_url else 40000 if
                             (_protected_site(url) or _public_cloud_docs(url) or _x_post_identity(url)) else 500000)
                segment_offset = data.get("content_offset")
                segment_total = data.get("content_total_chars")
                segmented_text = type(segment_offset) is int and type(segment_total) is int
                if ((content_offset is not None and not segmented_text) or
                    (segment_offset is None) != (segment_total is None) or
                    (segmented_text and (segment_offset is None or segment_total is None or
                                         segment_offset != (content_offset or 0) or
                                         segment_offset < 0 or not content or
                                         segment_offset + len(content) > segment_total or
                                         len(content) > max_chars))):
                    result.append({"url": url, "title": "", "content": "", "backend_used": self.name,
                                   "error": "Invalid bounded browser text segment", "error_code": "invalid_continuation"})
                    continue
                partial = (data.get("partial") is True or len(content) > max_chars or
                           bool(_x_post_identity(url) and not _x_census_verified(url, data, content)))
                next_url = data.get("next_text_url")
                base_url = urlparse(url)._replace(fragment="").geturl()
                offset = data.get("text_offset")
                valid_next = (isinstance(next_url, str) and
                              re.fullmatch(re.escape(base_url) + r"#hermes-extract-offset=([0-9]{1,8})", next_url) and
                              type(offset) is int and 0 <= offset < 2000000 and
                              offset < int(next_url.rsplit("=", 1)[1]) <= 2000000)
                remaining = int(data.get("remaining_more_replies") or 0)
                # The core validates every segment against content_total_chars;
                # append human-readable partial notes only for unsegmented pages.
                if partial and not segmented_text:
                    if valid_next:
                        note = f"[Hermes: page text continues in the browser; fetch next chunk with web_extract: {next_url}]"
                    elif type(offset) is int:
                        note = ("[Hermes: final bounded page-text chunk; overall article coverage is unverified.]"
                                if not data.get("text_capped") else
                                "[Hermes: page text exceeds the 2,000,000-character in-memory limit; remaining text is unavailable.]")
                    elif len(content) > max_chars and not data.get("partial"):
                        note = "[Hermes: extracted text exceeded the bounded provider transfer; remaining text is unavailable.]"
                    elif _x_post_identity(url):
                        reason = data.get("x_ui_unverified_reason")
                        note = ("[Hermes: X browser-visible reply census could not be certified; partial discussion"
                                + (f": {reason}" if isinstance(reason, str) and reason.strip() else "") + ".]")
                    elif data.get("reddit_source") == "authenticated-json":
                        note = ("[Hermes: authenticated Reddit JSON yielded "
                                f"{int(data.get('reddit_reply_count') or 0)} readable replies from "
                                f"{int(data.get('reddit_json_comment_nodes') or 0)} comment records; "
                                f"{remaining} unresolved comment stubs. The displayed comment count may "
                                "include removed comments; full coverage is unverified.]")
                    else:
                        note = (f"[Hermes: Reddit thread partial; {remaining} more-replies controls remain after "
                                f"{int(data.get('expanded_replies_controls') or 0)} bounded expansions; inspect the URL "
                                "with browser_navigate for further comments.]" if remaining else
                                "[Hermes: Reddit thread partial; the visible replies do not establish full comment coverage.]") if "reddit_reply_count" in data else (
                                "[Hermes: article may have pagination or collapsed content; full coverage is unverified. Inspect the URL with browser_navigate.]")
                    if kwargs.get("archive_full") and reddit_url:
                        content += "\n\n" + note
                    else:
                        content = content[:max_chars - len(note) - 2] + "\n\n" + note
                if len(content) > max_chars:
                    partial = True
                coverage = "partial" if partial else ("full" if data.get("coverage") == "full" else "unverified")
                result.append({"url": url, "title": title, "content": content[:max_chars], "raw_content": content[:max_chars],
                               "backend_used": self.name, "coverage": coverage,
                               **({"reddit_continuation_token": next_continuation_token}
                                  if next_continuation_token else {}),
                               **({"protected_origin": True} if _protected_site(url) else {}),
                               "metadata": {"sourceURL": final_url, "title": title,
                                            **({"authenticated": True} if site or
                                               (reddit_url and data.get("authenticated") is True) or
                                               # A signed-in X thread was read in the account's own view.
                                               (_x_post_identity(url) and data.get("x_signed_in") is True) else {})},
                               **({"content_snapshot": data["content_snapshot"]}
                                  if segmented_text and isinstance(data.get("content_snapshot"), str)
                                  and re.fullmatch(r"[0-9a-f]{64}", data["content_snapshot"]) else {}),
                               **({"content_offset": data["content_offset"],
                                   "content_total_chars": data["content_total_chars"],
                                   **({"next_content_offset": data["content_offset"] + len(str(data.get("content") or ""))}
                                      if data["content_offset"] + len(str(data.get("content") or "")) <
                                         data["content_total_chars"] else {})}
                                  if type(data.get("content_offset")) is int and
                                     type(data.get("content_total_chars")) is int else {}),
                               **({"x_ui_certified": True, "x_ui_post_id": data["x_ui_post_id"],
                                   **({"x_ui_cards": data["x_ui_cards"]} if not segmented_text else {}),
                                   "x_ui_reply_count": data["x_ui_reply_count"],
                                   "x_displayed_replies": data.get("x_displayed_replies"),
                                   "x_login_gated_omitted_conversation": data.get("x_login_gated_omitted_conversation") is True,
                                   **({"x_signed_in": True} if data.get("x_signed_in") is True else {}),
                                   "x_ui_remaining_controls": 0, "x_ui_unseen_hidden_cards": 0}
                                  if _x_post_identity(url) and not partial and
                                  _x_census_verified(url, data, str(data.get("content") or "")) else {}),
                               **({"reddit_reply_count": data["reddit_reply_count"]} if "reddit_reply_count" in data else {}),
                               **({"reddit_comment_count": data["reddit_comment_count"]} if "reddit_comment_count" in data else {}),
                               **({key: data[key] for key in (
                                   "reddit_ui_comment_nodes", "reddit_ui_card_count", "reddit_ui_placeholder_cards",
                                   "reddit_ui_card_census_certified",
                                   "reddit_partial_requests", "reddit_ui_certified", "reddit_ui_missing_bodies",
                                   "reddit_ui_remaining_controls", "reddit_ui_pending_loaders", "reddit_ui_expanded",
                                   "reddit_json_unresolved", "reddit_tombstone_count", "reddit_resumed",
                                   "reddit_partial_failures", "reddit_partial_missing_cursors")
                                   if key in data} if reddit_url else {}),
                               **({"reddit_deadline_exhausted": True} if reddit_url and partial and
                                  data.get("reddit_deadline_exhausted") is True else {}),
                               **({"reddit_cursor_interrupted": True} if reddit_url and partial and
                                  data.get("reddit_cursor_interrupted") is True else {}),
                               **({"reddit_json_comment_nodes": data["reddit_json_comment_nodes"],
                                   "reddit_source": "authenticated-json"} if data.get("reddit_source") == "authenticated-json" else {}),
                               **({"reddit_post": data["reddit_post"], "reddit_comments": data["reddit_comments"]}
                                  if kwargs.get("archive_full") and max_chars == 1000000
                                  and isinstance(data.get("reddit_post"), dict)
                                  and isinstance(data.get("reddit_comments"), list) else {}),
                               **({"partial": True, "remaining_more_replies": remaining} if partial else {})})
        return result
