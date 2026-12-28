from __future__ import annotations

import asyncio
import fcntl
import functools
import importlib.util
import ipaddress
import inspect
import json
import hashlib
import logging
import os
import re
import signal
import shlex
import subprocess
import shutil
import time
import uuid
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse, unquote
from urllib.request import Request, urlopen

from agent.web_search_provider import WebSearchProvider
try:
    from .human_action import HumanActionOutbox, KINDS as HUMAN_ACTION_KINDS, private_notices
except ImportError:  # The standalone provider test imports provider.py directly.
    from human_action import HumanActionOutbox, KINDS as HUMAN_ACTION_KINDS, private_notices


logger = logging.getLogger(__name__)


_RETRYABLE_ERROR_MARKERS = (
    "brd_retriable",
    "brd_billing_guard",
    "document_antibot",
    "scrape_retry_limit",
    "captcha",
    "cloudflare",
    "challenge",
    "access denied",
    "bot detected",
    "verification required",
    "checking your browser",
    "all scraping engines failed",
    "scrape_all_engines_failed",
    "empty content",
    "empty_content",
    "returned empty",
    "timeout",
    "timed out",
    "http 403",
    "status 403",
    "http 429",
    "status 429",
)


_BOT_PAGE_MARKERS = (
    "just a moment",
    "verify you are human",
    "verification required",
    "are you a robot",
    "checking your browser",
    "attention required",
    "access denied",
    "bot detected",
    "вы не робот",
    "подтвердите, что запросы отправляли вы",
    "yandex smartcaptcha",
    "доступ к сайту временно ограничен владельцем веб-ресурса",
)


def _is_reddit_atom_url(url: str) -> bool:
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    return (
        parsed.scheme in {"http", "https"}
        and hostname in {"reddit.com", "www.reddit.com"}
        and parsed.path.rstrip("/").endswith(".rss")
    )


def _is_reddit_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and parsed.hostname in {"reddit.com", "www.reddit.com"}


def _is_ozon_browser_url(url: str) -> bool:
    if not isinstance(url, str) or not 1 <= len(url) <= 2048 or not url.isascii():
        return False
    if (not url.startswith("https://") or re.search(r"[\x00-\x20\x7f\\]", url)
            or re.search(r"%(?![0-9a-fA-F]{2})", url)):
        return False
    try:
        target = urlparse(url)
        return (target.hostname in {"ozon.ru", "www.ozon.ru"}
                and target.netloc in {"ozon.ru", "www.ozon.ru", "ozon.ru:443", "www.ozon.ru:443"}
                and target.port in (None, 443))
    except ValueError:
        return False


def _ozon_product_id(url: str) -> Optional[str]:
    match = re.fullmatch(r"/product/(?:[^/]*-)?([0-9]+)/?", urlparse(url).path)
    return match.group(1) if match else None


def _ozon_payload_result(url: str, payload: dict, route: str) -> dict:
    final_url, title, content = payload.get("url"), payload.get("title"), payload.get("content")
    if (not isinstance(final_url, str) or not _is_ozon_browser_url(final_url)
            or not isinstance(content, str) or not content.strip() or len(content) > 100000
            or not isinstance(title, str) or len(title) > 1000 or payload.get("status") != 200):
        raise ValueError("unsafe or unusable regional browser document")
    requested_id = _ozon_product_id(url)
    if requested_id and _ozon_product_id(final_url) != requested_id:
        raise ValueError("regional browser redirected to another product")
    opening = (title + " " + content[:500]).lower()
    if any(marker in opening for marker in (*_BOT_PAGE_MARKERS, "captcha", "err_connection",
                                        "site can't be reached", "не удается получить доступ к сайту")):
        raise ValueError("regional browser captcha or connection page")
    return {"url": final_url, "title": title, "content": content,
            "backend_used": "regional-browser", "partial": bool(payload.get("partial")),
            "metadata": {"sourceURL": url, "requested_url": url, "finalURL": final_url,
                         "route": route, "coverage": "visible_text_only"}}


class _RegionalHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.title_open = False
        self.body_open = False
        self.title: List[str] = []
        self.body: List[str] = []

    def handle_starttag(self, tag, attrs):
        if self.hidden or tag in {"script", "style", "noscript", "svg", "template"}:
            self.hidden += 1
        elif tag == "title":
            self.title_open = True
        elif tag == "body":
            self.body_open = True

    def handle_endtag(self, tag):
        if self.hidden:
            self.hidden -= 1
        elif tag == "title":
            self.title_open = False
        elif tag == "body":
            self.body_open = False

    def handle_data(self, data):
        if self.hidden:
            return
        if self.title_open:
            self.title.append(data)
        if self.body_open:
            self.body.append(data)


class RegionalFetchAdapter:
    """Read-only, host-pinned public CBR HTML route through an existing regional node."""

    _HOSTS = {"cbr.ru", "www.cbr.ru"}
    _FAKEDNS = ipaddress.ip_network("198.18.0.0/15")

    def __init__(self, *, host: str, runner=None) -> None:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*@[A-Za-z0-9][A-Za-z0-9_.-]*", host):
            raise ValueError("regional fetch requires a fixed user@host target")
        self._host = host
        self._runner = runner or subprocess.run

    def extract_many(self, urls: List[str]) -> Dict[str, Dict[str, Any]]:
        results = {}
        for url in urls:
            target = urlparse(url)
            try:
                port = target.port
            except ValueError:
                port = -1
            if (target.scheme != "https" or target.hostname not in self._HOSTS
                    or target.username or target.password or port not in (None, 443)
                    or "\n" in url or "\r" in url or len(url) > 2048):
                results[url] = {"url": url, "title": "", "content": "", "error": "Regional route refused URL"}
                continue
            host = target.hostname
            ssh = [
                "ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=5",
                "-o", "ConnectionAttempts=1", self._host,
            ]
            curl = [
                "/usr/bin/curl", "-q", "--noproxy", "*", "--proto", "=https",
                "--max-redirs", "0", "--max-time", "12", "--max-filesize", "1048576",
            ]
            try:
                resolved = self._runner(ssh + [shlex.join(["/usr/bin/getent", "ahostsv4", host])],
                                        capture_output=True, timeout=8)
                addresses = {line.split()[0] for line in resolved.stdout[:8192].decode("ascii", errors="ignore").splitlines()
                             if line.split()}
                def accepted(address):
                    ip = ipaddress.ip_address(address)
                    return ip.is_global or ip in self._FAKEDNS
                if resolved.returncode or not addresses or not all(accepted(address) for address in addresses):
                    results[url] = {"url": url, "title": "", "content": "",
                                    "error": "Regional fetch refused unsafe DNS destination"}
                    continue
                address = sorted(addresses)[0]
                command = ssh + [shlex.join([*curl, "--resolve", f"{host}:443:{address}", "-fSs", url])]
                proc = self._runner(command, capture_output=True, timeout=22)
                if proc.returncode:
                    results[url] = {"url": url, "title": "", "content": "",
                                    "error": f"Regional fetch failed (exit {proc.returncode})"}
                    continue
                html = proc.stdout[:1048577].decode("utf-8", errors="replace")
                if len(proc.stdout) > 1048576 or "<html" not in html[:2048].lower():
                    results[url] = {"url": url, "title": "", "content": "", "error": "Regional fetch returned non-HTML or oversized content"}
                    continue
                parser = _RegionalHTML()
                parser.feed(html)
                content = "\n".join(line.strip() for line in parser.body if line.strip())
                truncated = len(content) > 100000
                results[url] = {"url": url, "title": " ".join(parser.title).strip(),
                                "content": content[:100000], "backend_used": "regional-fetch",
                                **({"partial": True} if truncated else {}),
                                "metadata": {"sourceURL": url, "route": "regional-readonly",
                                             **({"coverage": "regional_visible_text_truncated"} if truncated else {})}}
            except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                results[url] = {"url": url, "title": "", "content": "",
                                "error": f"Regional fetch failed ({type(exc).__name__})"}
        return results


class RegionalBrowserAdapter:
    """Ozon-only client for a fixed loopback CDP; local KZ or legacy SSH route."""

    _uses_ssh = True

    def __init__(self, *, host: str = "", runner=None, lease_dir=None, local=False) -> None:
        self._host = ""
        if self._uses_ssh and not local:
            configured = os.environ.get("HERMES_OZON_REMOTE_HOST", "")
            safe_host = r"(?:[A-Za-z_][A-Za-z0-9_-]{0,31}@)?[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?"
            if not configured or host != configured or not re.fullmatch(safe_host, host):
                raise ValueError("Regional browser requires its exact configured SSH target")
            self._host = host
        self._local = local
        self._authenticated = False
        self._route = "kz-local-ozon-cdp" if local else "regional-ozon-cdp"
        self._runner = runner or subprocess.run
        if lease_dir is None:
            name = "ozon-kz-browser-leases" if local else "ozon-browser-leases"
            from hermes_constants import get_hermes_home
            lease_dir = get_hermes_home() / "state" / name
        self._lease_dir = Path(lease_dir)

    def _command(self):
        script = (Path(__file__).resolve().parent / "ozon_remote.js").read_text(encoding="utf-8")
        if self._local:
            return [(os.environ.get("LOCAL_BROWSER_NODE") or shutil.which("node") or "node"), "-e", script]
        return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=5",
                "-o", "ConnectionAttempts=1", self._host,
                shlex.join(["/usr/bin/node", "-e", script])]

    def _input(self, **fields):
        return json.dumps({**({"mode": "kz-local"} if self._local else {}), **fields}).encode()

    def _prepare(self):
        if not self._authenticated and _browser_profile().isolated_profile():
            raise ValueError("Legacy dedicated browsers are not profile-local")
        self._lease_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self._lease_dir.is_symlink() or self._lease_dir.stat().st_mode & 0o077:
            raise OSError("unsafe Ozon lease directory permissions")

    def _write_lease(self, token, target_id=""):
        path = self._lease_dir / f"{token}.json"
        field = "contextId" if self._local else "targetId"
        data = json.dumps({"lease": token, field: target_id}).encode()
        temporary = self._lease_dir / f".{token}.{uuid.uuid4().hex}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory = os.open(self._lease_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

    def _forget(self, path):
        path.unlink()
        directory = os.open(self._lease_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _cleanup(self, lease):
        try:
            proc = self._runner(self._command(), input=self._input(action="cleanup", **lease),
                                capture_output=True, timeout=12)
            return (proc.returncode == 0 and len(proc.stdout) < 1000
                    and json.loads(proc.stdout).get("closed") is True)
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
            return False

    def _sweep_locked(self):
        failed = 0
        for path in self._lease_dir.glob("*.json"):
            try:
                if path.is_symlink():
                    raise ValueError("unsafe Ozon lease")
                lease = json.loads(path.read_text(encoding="utf-8"))
                field = "contextId" if self._local else "targetId"
                pattern = r"[A-Za-z0-9_-]{0,128}" if self._local else r"[0-9a-fA-F]{0,64}"
                if (path.name != f"{lease['lease']}.json" or
                        not re.fullmatch(r"[0-9a-f]{32}", lease["lease"]) or
                        not re.fullmatch(pattern, lease[field])):
                    raise ValueError("invalid lease")
                if self._cleanup(lease):
                    self._forget(path)
                else:
                    failed += 1
            except (OSError, ValueError, KeyError, TypeError):
                failed += 1
        return {"failed": failed}

    def sweep_leases(self):
        self._prepare()
        with (self._lease_dir / ".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._sweep_locked()

    @staticmethod
    def _target_id(stderr, local=False):
        if not isinstance(stderr, bytes):
            return ""
        label = rb"OZON_CONTEXT:" if local else rb"OZON_TARGET:"
        chars = rb"[A-Za-z0-9_-]{1,128}" if local else rb"[0-9a-fA-F]{1,64}"
        match = re.search(rb"(?:^|\n)" + label + b"(" + chars + rb")(?:\r?\n|$)", stderr[:4096])
        return match.group(1).decode("ascii") if match else ""

    def extract_many(self, urls: List[str]) -> Dict[str, Dict[str, Any]]:
        self._prepare()
        with (self._lease_dir / ".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._extract_locked(urls)

    def _extract_locked(self, urls: List[str]) -> Dict[str, Dict[str, Any]]:
        results = {}
        for url in urls:
            if not _is_ozon_browser_url(url):
                results[url] = {"url": url, "title": "", "content": "", "error": "Regional browser refused URL"}
                continue
            if self._sweep_locked()["failed"]:
                results[url] = {"url": url, "title": "", "content": "",
                                "error": "Regional browser pending tab cleanup"}
                continue
            token = uuid.uuid4().hex
            lease_path = self._lease_dir / f"{token}.json"
            self._write_lease(token)
            command = self._command()
            stderr = b""
            try:
                proc = self._runner(command, input=self._input(url=url, lease=token),
                                    capture_output=True, timeout=27)
                stderr = proc.stderr
                if len(proc.stdout) > 150000:
                    raise ValueError("remote process produced oversized output")
                payload = json.loads(proc.stdout)
                if not isinstance(payload, dict):
                    raise ValueError("invalid remote output")
                code = payload.get("error")
                if code or proc.returncode:
                    safe_code = code if code in {"captcha_or_connection", "connection_failed",
                                                  "navigation_failed", "empty_content", "url_refused",
                                                  "captcha", "login_required", "verification_required",
                                                  "auth_unavailable"} else "remote_failure"
                    results[url] = {"url": url, "title": "", "content": "",
                                    "error": f"Regional browser failed ({safe_code})",
                                    **({"human_action": safe_code} if self._authenticated
                                       and not proc.returncode and safe_code in HUMAN_ACTION_KINDS else {})}
                    continue
                if self._authenticated and payload.get("authenticated") is not True:
                    results[url] = {"url": url, "title": "", "content": "",
                                    "error": "Regional browser returned unauthenticated result",
                                    "human_action": "auth_unavailable"}
                    continue
                results[url] = _ozon_payload_result(url, payload, self._route)
                if self._authenticated:
                    results[url]["metadata"]["authenticated"] = True
            except (OSError, subprocess.TimeoutExpired, ValueError, TypeError) as exc:
                if isinstance(exc, subprocess.TimeoutExpired):
                    stderr = exc.stderr or b""
                results[url] = {"url": url, "title": "", "content": "",
                                "error": f"Regional browser failed ({type(exc).__name__})"}
            finally:
                target_id = self._target_id(stderr, self._local)
                if target_id:
                    self._write_lease(token, target_id)
                field = "contextId" if self._local else "targetId"
                lease = {"lease": token, field: target_id}
                closed = self._cleanup(lease)
                if not closed:
                    time.sleep(0.2)
                    closed = self._cleanup(lease)
                if closed:
                    self._forget(lease_path)
                else:
                    logger.warning("Ozon tab cleanup pending for lease %s", token)
                    if self._authenticated:
                        results[url] = {"url": url, "title": "", "content": "",
                                        "error": "Regional browser pending tab cleanup"}
        return results


@functools.cache
def _browser_profile():
    """Use the same routing policy in a source checkout and an installed sibling pair."""
    root = Path(__file__).resolve().parent
    path = root / "companions/local_browser/web_tab_lease.py"
    if not path.is_file():
        path = root.parent / "local_browser/web_tab_lease.py"
    spec = importlib.util.spec_from_file_location("ozon_browser_profile", path)
    if spec is None or spec.loader is None:
        raise ImportError("Local browser profile helper unavailable")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper


def _ozon_binding() -> tuple[Path, str]:
    from hermes_constants import get_hermes_home
    profile = _browser_profile()
    endpoint = profile.browser_setting("HERMES_OZON_CDP_URL")
    if profile.isolated_profile() or profile.browser_setting("HERMES_LOCAL_BROWSER_CDP_PORT") is not None:
        port = profile.cdp_port()
        if endpoint is not None and endpoint not in (f"http://127.0.0.1:{port}", f"http://127.0.0.1:{port}/"):
            raise ValueError("Ozon endpoint does not match the profile browser")
    else:
        # Only legacy single-profile deployments may use an independent browser.
        match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/?",
                             endpoint if endpoint is not None else "http://127.0.0.1:9228")
        if not match or int(match[1]) > 65535:
            raise ValueError("Invalid Ozon loopback endpoint")
        port = match[1]
    return get_hermes_home(), port


class AuthenticatedOzonAdapter(RegionalBrowserAdapter):
    """Read-only Ozon tab in the persistent signed-in browser, never cookie-copying."""

    _uses_ssh = False

    def __init__(self, *, runner=None, lease_dir=None):
        self._binding = home, port = _ozon_binding()
        directory = home / "state/ozon-auth-browser-leases" / f"cdp-{port}"
        self._profile_leases = lease_dir is None or Path(lease_dir) == directory
        if not self._profile_leases and _browser_profile().isolated_profile():
            raise ValueError("Unscoped Ozon lease directory")
        # Native Node CDP uses no credentials, Playwright, HOME or inherited Node options.
        # Freeze the same binding for navigation, timeout retries and janitor cleanup.
        env = {"HERMES_HOME": str(home), "HERMES_OZON_CDP_URL": f"http://127.0.0.1:{port}"}
        super().__init__(host="", runner=functools.partial(runner or subprocess.run, env=env),
                         local=False, lease_dir=lease_dir or directory)
        self._authenticated = True
        self._route = "kz-auth-ozon-cdp"

    def _prepare(self):
        if self._binding != _ozon_binding():
            raise ValueError("Ozon browser profile changed")
        if self._profile_leases:
            _browser_profile().validate_lease_root(self._lease_dir / "targets")
        super()._prepare()

    def _command(self):
        return [(os.environ.get("LOCAL_BROWSER_NODE") or shutil.which("node") or "node"),
                str(Path(__file__).resolve().parent / "ozon_authenticated.js")]


def _run_owned_ozon(command: list[str], *, input: bytes, timeout: float) -> subprocess.CompletedProcess:
    """Run disposable Chrome in one owned process group; kill any surviving children."""
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=True)
    killed = False
    try:
        try:
            stdout, stderr = process.communicate(input=input, timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            killed = True
            process.communicate(timeout=5)
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        if not killed:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


class EphemeralOzonAdapter:
    """Ozon-only disposable Chromium on KZ, independent of the interactive CDP profile."""

    def __init__(self, *, runner=None, lease_dir=None):
        self._runner = runner or _run_owned_ozon
        from hermes_constants import get_hermes_home
        self._lock_dir = Path(lease_dir or get_hermes_home() / "state/ozon-kz-browser-leases")

    def extract_many(self, urls: List[str]) -> Dict[str, Dict[str, Any]]:
        if _browser_profile().isolated_profile():
            raise ValueError("Shared Ozon public seed is not profile-local")
        self._lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self._lock_dir.is_symlink() or self._lock_dir.stat().st_mode & 0o077:
            raise OSError("unsafe Ozon lease directory permissions")
        results = {}
        with (self._lock_dir / ".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for url in urls:
                if not _is_ozon_browser_url(url):
                    results[url] = {"url": url, "title": "", "content": "", "error": "Regional browser refused URL"}
                    continue
                command = [(os.environ.get("LOCAL_BROWSER_NODE") or shutil.which("node") or "node"), str(Path(__file__).resolve().parent / "ozon_ephemeral.js")]
                try:
                    proc = self._runner(command, input=json.dumps({"url": url}).encode(), timeout=27)
                    if len(proc.stdout) > 150000:
                        raise ValueError("oversized browser output")
                    payload = json.loads(proc.stdout)
                    if not isinstance(payload, dict):
                        raise ValueError("invalid browser output")
                    code = payload.get("error")
                    if code or proc.returncode:
                        safe = code if code in {"captcha_or_connection", "connection_failed",
                                                 "navigation_failed", "empty_content", "url_refused"} else "remote_failure"
                        results[url] = {"url": url, "title": "", "content": "",
                                        "error": f"Regional browser failed ({safe})"}
                        continue
                    results[url] = _ozon_payload_result(url, payload, "kz-local-ozon-ephemeral")
                except (OSError, subprocess.TimeoutExpired, ValueError, TypeError) as exc:
                    results[url] = {"url": url, "title": "", "content": "",
                                    "error": f"Regional browser failed ({type(exc).__name__})"}
        return results


class FreeRescueAdapter:
    """One free-tier ring pass; page completeness is not guaranteed by its vendors."""

    def extract_many(self, urls: List[str]) -> Dict[str, Dict[str, Any]]:
        from plugins.web.keyless_mcp import _KEYLESS_EXTRACTORS, _is_rate_limitish, _ring_order

        # The upstream ring can walk four 30-second vendors per URL. Only two
        # free vendors fit inside a bounded extraction tool call. Its order
        # already excludes providers pinned to paid tiers.
        order = _ring_order("resilient-extract")[:2]
        results = {}
        for url in urls:
            last_error = "No free extraction vendor configured"
            for vendor in order:
                try:
                    rows = _KEYLESS_EXTRACTORS[vendor]([url])
                except Exception as exc:
                    last_error = f"Free rescue vendor failed ({type(exc).__name__})"
                    if not _is_rate_limitish(str(exc)):
                        break
                    continue
                item = next((row for row in rows if row.get("url") == url), None)
                if item is None:
                    last_error = "Free rescue returned no result for URL"
                    break
                last_error = str(item.get("error") or "Free rescue returned empty content")
                if not item.get("error") and str(item.get("content") or "").strip():
                    item["backend_used"] = f"keyless-{vendor}"
                    item.setdefault("metadata", {})["vendor"] = vendor
                    results[url] = item
                    break
                if not _is_rate_limitish(last_error):
                    break
            if url not in results:
                results[url] = {"url": url, "title": "", "content": "", "error": last_error}
        return results



def _brightdata_no_billable_costs() -> bool:
    """Best-effort stop signal, not an API for the remaining shared free credits."""
    from agent.web_search_provider import get_provider_env

    key = get_provider_env("BRIGHTDATA_API_KEY")
    if not key:
        return False
    request = Request("https://api.brightdata.com/customer/balance",
                      headers={"Authorization": f"Bearer {key}"})
    try:
        with urlopen(request, timeout=6) as response:
            account = json.loads(response.read(4096))
        return isinstance(account, dict) and float(account.get("pending_costs", -1)) == 0
    except (OSError, ValueError, TypeError):
        return False


def load_plugin_settings() -> Dict[str, Any]:
    try:
        from hermes_cli.config import load_config

        web_config = (load_config().get("web") or {})
        raw = (web_config.get("resilient_extract") or {})
    except Exception:
        raw = {}
        web_config = {}
    primary = str(raw.get("primary_backend") or "firecrawl").strip().lower()
    secondary = str(raw.get("secondary_backend") or "").strip().lower()
    tertiary = str(raw.get("tertiary_backend") or "").strip().lower()
    domains_raw = raw.get("prefer_secondary_domains") or []
    if isinstance(domains_raw, str):
        domains_raw = domains_raw.split(",")
    domains = [
        str(domain).strip().lower().lstrip(".")
        for domain in domains_raw
        if str(domain).strip()
    ]
    tertiary_domains_raw = raw.get("prefer_tertiary_domains") or []
    if isinstance(tertiary_domains_raw, str):
        tertiary_domains_raw = tertiary_domains_raw.split(",")
    tertiary_domains = [
        str(domain).strip().lower().lstrip(".")
        for domain in tertiary_domains_raw
        if str(domain).strip()
    ]
    regional_domains_raw = raw.get("regional_fetch_domains") or []
    if isinstance(regional_domains_raw, str):
        regional_domains_raw = regional_domains_raw.split(",")
    regional_domains = [
        str(domain).strip().lower().lstrip(".")
        for domain in regional_domains_raw
        if str(domain).strip()
    ]
    try:
        limit = int(raw.get("max_browser_fallbacks_per_call", 0))
    except (TypeError, ValueError):
        limit = 0
    try:
        free_limit = int(raw.get("max_keyless_fallbacks_per_call", 0))
    except (TypeError, ValueError):
        free_limit = 0
    try:
        per_url_timeout = float(raw.get("per_url_timeout_seconds", 240))
    except (TypeError, ValueError):
        per_url_timeout = 240
    try:
        brightdata_stage_timeout = float(raw.get("brightdata_stage_timeout_seconds", 75))
    except (TypeError, ValueError):
        brightdata_stage_timeout = 75
    auth_domains = web_config.get("authenticated_extract_domains") or []
    if isinstance(auth_domains, str):
        auth_domains = auth_domains.split(",")
    return {
        "primary_backend": primary,
        "authenticated_extract_domains": [
            domain.strip().lower().lstrip(".") for domain in auth_domains
            if isinstance(domain, str) and domain.strip()
        ],
        "secondary_backend": secondary,
        "tertiary_backend": tertiary,
        "prefer_secondary_domains": domains,
        "prefer_tertiary_domains": tertiary_domains,
        "regional_fetch_host": str(raw.get("regional_fetch_host") or "").strip(),
        "regional_fetch_domains": regional_domains,
        "regional_browser_host": str(raw.get("regional_browser_host", raw.get("regional_fetch_host")) or "").strip(),
        "max_keyless_fallbacks_per_call": max(0, min(free_limit, 5)),
        "per_url_timeout_seconds": max(1.0, min(per_url_timeout, 290.0)),
        "brightdata_stage_timeout_seconds": max(1.0, min(brightdata_stage_timeout, 120.0)),
        "human_action_target": str(raw.get("human_action_target") or "").strip(),
        "human_action_novnc_url": str(raw.get("human_action_novnc_url") or "").strip(),
        "max_browser_fallbacks_per_call": max(0, min(limit, 50)),
    }


class BrowserFallbackAdapter:
    _EXPRESSION = "JSON.stringify({title:document.title||'',url:location.href,content:(document.body&&document.body.innerText)||''})"

    def __init__(self, *, navigate=None, evaluate=None, cleanup=None) -> None:
        if navigate is None or evaluate is None or cleanup is None:
            from tools.browser_tool import browser_console, browser_navigate
            from tools.browser_tool_lifecycle import cleanup_browser

            navigate = navigate or browser_navigate
            evaluate = evaluate or browser_console
            cleanup = cleanup or cleanup_browser
        self._navigate = navigate
        self._evaluate = evaluate
        self._cleanup = cleanup

    @staticmethod
    def _decode_payload(raw: str) -> Dict[str, Any]:
        outer = json.loads(raw)
        if not outer.get("success"):
            raise RuntimeError(str(outer.get("error") or "Browser operation failed"))
        result = outer.get("result")
        if isinstance(result, str):
            result = json.loads(result)
        if not isinstance(result, dict):
            raise RuntimeError("Browser evaluation returned no document payload")
        return result

    def extract_many(self, urls: List[str]) -> Dict[str, Dict[str, Any]]:
        task_id = f"resilient-extract-{uuid.uuid4().hex}"
        recovered: Dict[str, Dict[str, Any]] = {}
        try:
            for url in urls:
                try:
                    navigation = json.loads(self._navigate(url, task_id=task_id))
                    if not navigation.get("success"):
                        raise RuntimeError(str(navigation.get("error") or "Navigation failed"))
                    if navigation.get("bot_detection_warning"):
                        raise RuntimeError("Browser fallback still hit bot detection")
                    payload = self._decode_payload(
                        self._evaluate(expression=self._EXPRESSION, task_id=task_id)
                    )
                    page_text = " ".join(
                        (str(payload.get("title") or ""), str(payload.get("content") or ""))
                    ).lower()
                    page_title = str(payload.get("title") or "").strip().lower()
                    if not str(payload.get("content") or "").strip():
                        raise RuntimeError("Browser fallback returned empty content")
                    if page_title in {"401", "403", "407", "429", "502", "503"}:
                        raise RuntimeError(
                            f"Browser fallback returned HTTP status page {page_title}"
                        )
                    if any(marker in page_text for marker in _BOT_PAGE_MARKERS):
                        raise RuntimeError("Browser fallback still hit bot detection")
                    recovered[url] = {
                        "url": str(payload.get("url") or url),
                        "title": str(payload.get("title") or navigation.get("title") or ""),
                        "content": str(payload.get("content") or ""),
                    }
                except Exception as exc:
                    recovered[url] = {
                        "url": url,
                        "title": "",
                        "content": "",
                        "error": f"Browser fallback failed: {exc}",
                    }
        finally:
            self._cleanup(task_id=task_id)
        return recovered


def _github_raw_target(url: str) -> bool:
    try:
        p = urlparse(url)
        parts = unquote(p.path).split('/')[1:]
        return (p.scheme == 'https' and p.netloc == 'raw.githubusercontent.com'
                and not (p.query or p.fragment or p.params)
                and len(parts) >= 4 and '%2f' not in p.path.lower()
                and all(part not in ('', '.', '..') for part in parts)
                and not any(c in unquote(p.path) for c in '\\\r\n\x00'))
    except (ValueError, TypeError):
        return False


def _github_raw_read(url: str, *, opener=None) -> Dict[str, Any]:
    from urllib.error import HTTPError
    from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler

    row = {'url': url, 'title': unquote(urlparse(url).path.rsplit('/', 1)[-1]),
           'content': '', 'backend_used': 'github-raw-direct', 'attempted_backends': ['github-raw-direct']}
    if not _github_raw_target(url):
        return {**row, 'error': 'Not an eligible public GitHub Raw URL'}
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    if opener is None:
        opener = build_opener(ProxyHandler({}), NoRedirect()).open
    req = Request(url, headers={'Accept': 'text/plain, application/json, application/xml',
                                'Accept-Encoding': 'identity', 'User-Agent': 'Hermes public raw reader'})
    limit = 2 * 1024 * 1024
    try:
        with opener(req, timeout=5) as response:
            mime = response.headers.get_content_type()
            if response.status != 200 or mime in ('text/html', 'application/xhtml+xml') or not (
                    mime.startswith('text/') or mime in ('application/json', 'application/xml', 'application/yaml', 'application/javascript')):
                return {**row, 'error': 'GitHub Raw returned an unsupported response type'}
            data = response.read(limit + 1)
        if len(data) > limit:
            return {**row, 'error': 'GitHub Raw file exceeds the 2 MiB safety limit'}
        text = data.decode('utf-8')
        if not text.strip() or '\x00' in text or re.match(r'\s*(?:<!doctype\s+html|<html\b)', text, re.I):
            return {**row, 'error': 'GitHub Raw returned empty content or an HTML shell'}
        return {**row, 'content': text, 'coverage': 'full'}
    except HTTPError as exc:
        return {**row, 'error': f'GitHub Raw HTTP {exc.code}', 'status_code': exc.code}
    except (OSError, UnicodeError, ValueError):
        return {**row, 'error': 'GitHub Raw request or UTF-8 decoding failed'}


class ResilientExtractProvider(WebSearchProvider):
    # This composite owns bounded fallback, typed policy failures and per-URL coverage.
    # Core must not run a second, unvalidated whole-batch rescue after it returns.
    owns_extract_rescue = True

    def _notice_sink(self):
        if self._human_action_notifier is not None:
            return self._human_action_notifier
        from hermes_constants import get_hermes_home
        home = Path(get_hermes_home())
        if private_notices(home):
            return HumanActionOutbox(home / 'state/web-human-action-outbox.sqlite', home / 'kanban.db').enqueue
        return None

    def requires_authenticated_origin(self, url: str) -> bool:
        """Bypass the shared cache for signed-in Reddit and dynamic public X post views.

        The existing core cache guard is exposed under this name; public X
        pages still use the normal anonymous local-browser route.
        """
        parsed = urlparse(url)
        return _is_reddit_url(url) or bool(
            parsed.scheme == "https" and
            parsed.hostname in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} and
            not parsed.query and re.fullmatch(r"/[^/]+/status/\d+/?", parsed.path, re.I))

    def __init__(
        self,
        *,
        primary_provider=None,
        primary_backend: str = "firecrawl",
        authenticated_extract_domains: Optional[List[str]] = None,
        secondary_provider=None,
        secondary_backend: str = "",
        tertiary_provider=None,
        tertiary_backend: str = "",
        prefer_secondary_domains: Optional[List[str]] = None,
        prefer_tertiary_domains: Optional[List[str]] = None,
        regional_fetch_host: str = "",
        regional_fetch_domains: Optional[List[str]] = None,
        regional_fetch_adapter=None,
        regional_browser_host: str = "",
        regional_browser_adapter=None,
        free_rescue_adapter=None,
        max_keyless_fallbacks_per_call: int = 0,
        brightdata_balance_checker=None,
        human_action_target: str = "",
        human_action_novnc_url: str = "",
        human_action_notifier=None,
        per_url_timeout_seconds: float = 240,
        brightdata_stage_timeout_seconds: float = 75,
        direct_atom_adapter=None,
        browser_adapter=None,
        max_browser_fallbacks_per_call: int = 0,
    ) -> None:
        self._primary_provider = primary_provider
        self._primary_backend = primary_backend
        self._authenticated_extract_domains = tuple(
            d.strip().lower().lstrip(".") for d in (authenticated_extract_domains or [])
            if isinstance(d, str) and re.fullmatch(r"[a-z0-9.-]+", d.strip().lower().lstrip("."))
        )
        self._secondary_provider = secondary_provider
        self._secondary_backend = secondary_backend
        self._tertiary_provider = tertiary_provider
        self._tertiary_backend = tertiary_backend
        self._prefer_secondary_domains = tuple(
            domain.strip().lower().lstrip(".")
            for domain in (prefer_secondary_domains or [])
            if domain.strip()
        )
        self._prefer_tertiary_domains = tuple(
            domain.strip().lower().lstrip(".")
            for domain in (prefer_tertiary_domains or [])
            if domain.strip()
        )
        self._regional_fetch_host = regional_fetch_host
        self._regional_fetch_domains = frozenset(regional_fetch_domains or []) & RegionalFetchAdapter._HOSTS
        self._regional_fetch_adapter = regional_fetch_adapter
        self._regional_browser_host = regional_browser_host
        self._regional_browser_adapter = regional_browser_adapter
        self._free_rescue_adapter = free_rescue_adapter
        self._max_keyless_fallbacks_per_call = max(0, min(int(max_keyless_fallbacks_per_call), 5))
        self._brightdata_balance_checker = brightdata_balance_checker or _brightdata_no_billable_costs
        self._human_action_notifier = human_action_notifier
        if self._human_action_notifier is None and human_action_target and human_action_novnc_url:
            from hermes_constants import get_hermes_home
            home = Path(get_hermes_home())
            self._human_action_notifier = HumanActionOutbox(
                home / "state" / "web-human-action-outbox.sqlite", home / "kanban.db"
            ).enqueue
        self._per_url_timeout_seconds = max(0.01, min(float(per_url_timeout_seconds), 290.0))
        self._brightdata_stage_timeout_seconds = max(0.01, min(float(brightdata_stage_timeout_seconds), 120.0))
        self._direct_atom_adapter = direct_atom_adapter
        self._browser_adapter = browser_adapter
        self._max_browser_fallbacks_per_call = max(0, int(max_browser_fallbacks_per_call))

    @property
    def name(self) -> str:
        return "resilient-extract"

    @property
    def display_name(self) -> str:
        routes = [self._primary_backend]
        if self._secondary_backend:
            routes.append(self._secondary_backend)
        if self._tertiary_backend:
            routes.append(self._tertiary_backend)
        if self._max_browser_fallbacks_per_call:
            routes.append("Browser Use")
        return f"Resilient Extract ({' ↔ '.join(routes)})"

    def _resolve_primary_provider(self):
        if self._primary_provider is not None:
            return self._primary_provider
        if self._primary_backend == self.name:
            return None
        from agent.web_search_registry import get_provider

        return get_provider(self._primary_backend)

    def _resolve_secondary_provider(self):
        if self._secondary_provider is not None:
            return self._secondary_provider
        if not self._secondary_backend or self._secondary_backend == self.name:
            return None
        from agent.web_search_registry import get_provider

        return get_provider(self._secondary_backend)

    def _resolve_tertiary_provider(self):
        if not self._tertiary_backend or self._tertiary_backend == self.name:
            return None
        if self._tertiary_provider is not None:
            return self._tertiary_provider
        from agent.web_search_registry import get_provider

        return get_provider(self._tertiary_backend)

    def _requires_auth(self, url: str) -> bool:
        parsed = urlparse(url)
        hostname = unquote(parsed.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
        # Google Cloud documentation is public even though the broad google.com
        # account policy also matches its hostname. An explicit docs-specific
        # policy still wins; redirects to other Google account hosts stay gated.
        if (parsed.scheme == "https" and hostname in {"cloud.google.com", "docs.cloud.google.com"}
                and parsed.netloc.lower() in {hostname, f"{hostname}:443"}
                and hostname not in self._authenticated_extract_domains):
            return False
        return (parsed.scheme in {"http", "https"} and any(
            hostname == domain or hostname.endswith("." + domain)
            for domain in self._authenticated_extract_domains))

    def _prefers_secondary(self, url: str) -> bool:
        hostname = (urlparse(url).hostname or "").lower()
        # Public Google Cloud docs can exceed the browser worker's protected
        # transfer cap; its browser route exposes bounded continuation chunks.
        if hostname in {"cloud.google.com", "docs.cloud.google.com"} and self._secondary_backend == "local-browser":
            return True
        return any(
            hostname == domain or hostname.endswith(f".{domain}")
            for domain in self._prefer_secondary_domains
        )

    def _prefers_tertiary(self, url: str) -> bool:
        hostname = (urlparse(url).hostname or "").lower()
        return any(
            hostname == domain or hostname.endswith(f".{domain}")
            for domain in self._prefer_tertiary_domains
        )

    def _prefers_regional(self, url: str) -> bool:
        return (urlparse(url).hostname or "").lower() in self._regional_fetch_domains

    async def _recover_reuters_syndication(self, url: str, failed: Dict[str, Any], secondary_provider):
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in {"reuters.com", "www.reuters.com"}:
            return None
        match = re.fullmatch(r"/.+?/([a-z0-9-]+)-(20\d{2}-\d{2}-\d{2})/?", parsed.path)
        if not match:
            return None
        slug = match.group(1)
        try:
            published = date.fromisoformat(match.group(2)).strftime("%d %b %Y").lower()
        except ValueError:
            return None
        words = slug.split("-")
        if len(words) < 6:
            return None
        search_provider = secondary_provider if self._secondary_backend == "local-browser" else None
        if search_provider is None:
            from agent.web_search_registry import get_provider
            search_provider = get_provider("local-browser")
        if search_provider is None or not search_provider.supports_search():
            return None
        query = f'site:channelnewsasia.com/business/ "{" ".join(words)}" Reuters'
        try:
            found = await asyncio.to_thread(search_provider.search, query, limit=5)
            if not found.get("success"):
                return None
            for row in (found.get("data") or {}).get("web", [])[:5]:
                source = str(row.get("url") or "")
                candidate = urlparse(source)
                if candidate.scheme != "https" or candidate.hostname not in {"channelnewsasia.com", "www.channelnewsasia.com"}:
                    continue
                candidate_slug = re.fullmatch(r"/business/([a-z0-9-]+)-\d+/?", candidate.path)
                if not candidate_slug or len(set(words) & set(candidate_slug.group(1).split("-"))) < len(set(words)) * 0.8:
                    continue
                extracted = (await self._call_provider(search_provider, [source]))[0]
                body = str(extracted.get("content") or "")
                final = urlparse(str((extracted.get("metadata") or {}).get("sourceURL") or extracted.get("url") or ""))
                if (extracted.get("error") or len(body) < 600 or published not in body[:1500].lower() or
                    final.hostname not in {"channelnewsasia.com", "www.channelnewsasia.com"} or
                    not re.search(r"(?im)^\s*Source:\s*Reuters\s*$", body) or
                    self._fallback_reason(extracted) is not None):
                    continue
                return {
                    "url": url,
                    "title": str(extracted.get("title") or row.get("title") or ""),
                    "content": body,
                    "partial": True,  # Same attributed story, not attested full original article.
                    "backend_used": "syndication",
                    "fallback_from": failed.get("backend_used"),
                    "fallback_reason": self._fallback_reason(failed) or "publisher_blocked",
                    "attempted_backends": [*failed.get("attempted_backends", []), "syndication"],
                    "metadata": {"original_url": url, "sourceURL": url, "syndicated_url": source,
                                 "attribution": "Reuters", "coverage": "syndicated_article"},
                }
        except (AttributeError, IndexError, OSError, TimeoutError, ValueError) as exc:
            logger.info("Reuters syndication lookup failed: %s", type(exc).__name__)
        return None

    async def _recover_ft_preview(self, url: str, failed: Dict[str, Any], secondary_provider):
        parsed = urlparse(url)
        if (parsed.scheme != "https" or parsed.hostname not in {"ft.com", "www.ft.com"} or
            not re.fullmatch(r"/content/[0-9a-f-]{36}", parsed.path)):
            return None
        search_provider = secondary_provider if self._secondary_backend == "local-browser" else None
        if search_provider is None:
            from agent.web_search_registry import get_provider
            search_provider = get_provider("local-browser")
        if search_provider is None or not search_provider.supports_search():
            return None
        try:
            found = await asyncio.to_thread(search_provider.search, f"site:ft.com{parsed.path}", limit=5)
            if not found.get("success"):
                return None
            for row in (found.get("data") or {}).get("web", [])[:5]:
                candidate = urlparse(str(row.get("url") or ""))
                if candidate.scheme != "https" or candidate.hostname not in {"ft.com", "www.ft.com"} or candidate.path != parsed.path:
                    continue
                snippet = str(row.get("description") or "").rsplit(" — ", 1)[-1].removesuffix("Read more").strip()
                if len(snippet) < 60 or len(snippet) > 1000:
                    continue
                return {
                    "url": url,
                    "title": str(row.get("title") or "FT article (preview only)"),
                    "content": "Search-index preview only; the full article was not retrieved.\n" + snippet,
                    "partial": True,
                    "backend_used": "search-preview",
                    "fallback_from": failed.get("backend_used"),
                    "fallback_reason": self._fallback_reason(failed) or "publisher_blocked",
                    "attempted_backends": [*failed.get("attempted_backends", []), "search-preview"],
                    "metadata": {"original_url": url, "sourceURL": url, "coverage": "search_snippet_only"},
                }
        except (AttributeError, OSError, TimeoutError, ValueError) as exc:
            logger.info("FT preview lookup failed: %s", type(exc).__name__)
        return None

    async def _call_provider(self, provider, urls: List[str], **kwargs):
        if not urls:
            return []
        method = provider.extract
        # Every backend sees one requested URL per dispatch. Neither a short
        # batch nor provider response reordering may file page B under page A.
        slots = asyncio.Semaphore(2 if getattr(provider, "name", "") == "local-browser" else 3)
        requested = set(urls)

        async def one(url):
            async with slots:
                if getattr(provider, "name", "") == "brightdata-unlocker":
                    try:
                        free_guard = await asyncio.to_thread(self._brightdata_balance_checker)
                    except Exception:
                        free_guard = False
                    if not free_guard:
                        return {"url": url, "title": "", "content": "",
                                "error": "BRD_BILLING_GUARD: balance unknown or billable costs detected"}
                try:
                    call_kwargs = ({**kwargs, "fast_mode": True}
                                   if getattr(provider, "name", "") == "brightdata-unlocker" else kwargs)
                    async def invoke():
                        call = (method([url], **call_kwargs) if inspect.iscoroutinefunction(method)
                                else asyncio.to_thread(method, [url], **call_kwargs))
                        return (await asyncio.wait_for(call, timeout=self._brightdata_stage_timeout_seconds)
                                if getattr(provider, "name", "") == "brightdata-unlocker" else await call)
                    rows = await invoke()
                    retried_local = bool(
                        getattr(provider, "name", "") == "local-browser" and
                        isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) and
                        rows[0].get("error") and not rows[0].get("human_action") and
                        rows[0].get("error_code") in {"worker_error", "navigation_timeout",
                                                      "navigation_error", "cdp_unavailable", "news_unresolved"})
                    if retried_local:
                        rows = await invoke()  # same signed-in context, fresh owned tab, one bounded retry
                except asyncio.TimeoutError:
                    return {"url": url, "title": "", "content": "",
                            "error": "BRD_RETRIABLE: Bright Data stage timeout"}
                except Exception as exc:
                    return {"url": url, "title": "", "content": "",
                            "error": f"Extraction backend failed ({type(exc).__name__})"}
                if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                    return {"url": url, "title": "", "content": "",
                            "error": "Extraction backend returned no unique result for this URL"}
                row = rows[0]
                if retried_local:
                    row["attempted_backends"] = ["local-browser", "local-browser"]
                metadata = row.get("metadata") or {}
                metadata = metadata if isinstance(metadata, dict) else {}
                if not self._requires_auth(url) and any(
                    self._requires_auth(value) for value in
                    (row.get("url"), row.get("sourceURL"), row.get("finalURL"),
                     metadata.get("sourceURL"), metadata.get("finalURL"))
                    if isinstance(value, str)
                ):
                    # Return only safe fields: extra provider fields can contain
                    # signed-in page text or private final URLs too.
                    return {"url": url, "title": "", "content": "", "raw_content": "",
                            "error": "Public extraction redirected to authenticated origin",
                            "blocked_by_policy": True, "metadata": {},
                            "backend_used": getattr(provider, "name", "") or "none",
                            "attempted_backends": row.get("attempted_backends", [getattr(provider, "name", "")])}
                reported = row.get("url")
                if reported != url:
                    # A URL outside this request may be a redirect. Another
                    # requested URL is never a valid mapping for THIS request.
                    if not isinstance(reported, str) or not reported or reported in requested:
                        return {"url": url, "title": "", "content": "",
                                "error": "Extraction backend returned another requested URL"}
                    row.setdefault("metadata", {})["requested_url"] = url
                status = self._not_found_status(row)
                if status is not None:
                    row["error"] = f"HTTP {status}: not found"
                    row["content"] = ""
                    row["raw_content"] = ""
                    row["status_code"] = status
                if getattr(provider, "name", "") == "local-browser" and row.get("human_action") in HUMAN_ACTION_KINDS:
                    if (notify := self._notice_sink()) is not None:
                        try:
                            await asyncio.wait_for(
                                asyncio.to_thread(notify, url, row["human_action"]),
                                timeout=0.8,
                            )
                        except Exception as exc:
                            logger.warning("Human-action outbox enqueue failed: %s", type(exc).__name__)
                return row

        return list(await asyncio.gather(*(one(url) for url in urls)))

    def is_available(self) -> bool:
        primary = self._resolve_primary_provider()
        if primary is None:
            return False
        try:
            return bool(primary.is_available() and primary.supports_extract())
        except AttributeError:
            return bool(primary.is_available())

    def supports_search(self) -> bool:
        return False

    def supports_extract(self) -> bool:
        return True

    @staticmethod
    def _x_completeness_claim(result: Dict[str, Any]) -> bool:
        # Logged out, the login gate bounds what the page can show; signed in, the local-browser
        # census certified the thread itself. Exactly one of the two claims may be present.
        gated = result.get("x_login_gated_omitted_conversation") is True
        signed_in = result.get("x_signed_in") is True
        return gated != signed_in

    @staticmethod
    def _x_coverage(result: Dict[str, Any]) -> Optional[str]:
        requested = urlparse(str(result.get("url") or ""))
        root = re.fullmatch(r"/([^/]+)/status/(\d+)/?", requested.path, re.I)
        if (requested.scheme != "https" or requested.hostname not in
                {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} or not root):
            return None
        cards = result.get("x_ui_cards")
        raw_metadata = result.get("metadata")
        metadata: Dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
        final = urlparse(str(metadata.get("sourceURL") or ""))
        final_root = re.fullmatch(r"/([^/]+)/status/(\d+)/?", final.path, re.I)
        if (cards is None and result.get("backend_used") == "local-browser" and
                result.get("x_ui_certified") is True and
                ResilientExtractProvider._x_completeness_claim(result) and
                result.get("x_ui_remaining_controls") == 0 and
                result.get("x_ui_unseen_hidden_cards") == 0 and
                not result.get("partial") and result.get("coverage") == "full" and
                final.scheme == "https" and final.hostname in
                {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} and
                final_root is not None and root is not None and
                (final_root[1].lower(), final_root[2]) == (root[1].lower(), root[2]) and
                result.get("x_ui_post_id") == root[2] and
                type(result.get("x_ui_reply_count")) is int and result["x_ui_reply_count"] >= 0 and
                type(result.get("content_offset")) is int and result["content_offset"] >= 0 and
                type(result.get("content_total_chars")) is int and
                result["content_total_chars"] > result["content_offset"] + len(str(result.get("content") or "")) and
                isinstance(result.get("content_snapshot"), str) and
                re.fullmatch(r"[0-9a-f]{64}", result["content_snapshot"])):
            # local-browser verified every ID/body against the full discussion
            # before chunking it, then withheld oversized card bodies from metadata.
            return "full"
        valid = (result.get("backend_used") == "local-browser" and
                 result.get("x_ui_certified") is True and
                 ResilientExtractProvider._x_completeness_claim(result) and
                 not result.get("partial") and result.get("coverage") == "full" and
                 final.scheme == "https" and final.hostname in
                 {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} and
                 final_root is not None and
                 (final_root[1].lower(), final_root[2]) == (root[1].lower(), root[2]) and
                 isinstance(cards, list) and bool(cards) and
                 result.get("x_ui_post_id") == root[2] and
                 type(result.get("x_ui_reply_count")) is int and
                 result["x_ui_reply_count"] == len(cards) - 1 and
                 not result.get("x_ui_remaining_controls") and
                 not result.get("x_ui_unseen_hidden_cards"))
        if valid and isinstance(cards, list):
            body = str(result.get("content") or "")
            seen = set()
            for index, card in enumerate(cards):
                if not isinstance(card, dict):
                    valid = False
                    break
                author, post_id, text = card.get("author"), card.get("id"), card.get("body")
                if (not isinstance(author, str) or not re.fullmatch(r"[\w-]+", author) or
                        not isinstance(post_id, str) or not re.fullmatch(r"\d+", post_id) or
                        not isinstance(text, str) or not text.strip() or post_id in seen or
                        text not in body or f"https://x.com/{author}/status/{post_id}" not in body or
                        (index == 0 and (author.lower(), post_id) != (root[1].lower(), root[2]))):
                    valid = False
                    break
                seen.add(post_id)
        return "full" if valid else "unverified"

    @staticmethod
    def _reddit_bare_reply_count(content: str) -> int:
        """Recognize rendered Reddit author/bullet/time/body without a `u/` prefix."""
        section = re.search(r"comments section|комментарии", content, re.I)
        lines = (content[section.end():] if section else content).splitlines()
        count = 0
        for index, line in enumerate(lines):
            if not re.fullmatch(r"[A-Za-z0-9_-]{2,30}", line.strip()) or index + 2 >= len(lines):
                continue
            if lines[index + 1].strip() != "•" or not re.fullmatch(
                r"\d+\s*(?:m|h|d|mo|yr)\s+ago", lines[index + 2].strip(), re.I
            ):
                continue
            for body_line in lines[index + 3:index + 9]:
                text = body_line.strip()
                if not text or re.search(r"\bcommenter\b", text, re.I):
                    continue
                if (len(text) >= 10 and not re.fullmatch(
                    r"(?:\[(?:deleted|removed)\]|reply|share|\d+\s+more\s+repl(?:y|ies))", text, re.I
                )):
                    count += 1
                break
        return count

    @staticmethod
    def _reddit_coverage(result: Dict[str, Any]) -> Optional[str]:
        parsed = urlparse(str(result.get("url") or ""))
        if parsed.hostname not in {"reddit.com", "www.reddit.com"} or "/comments/" not in parsed.path.lower():
            return None
        body = str(result.get("content") or "")
        metadata = result.get("metadata")
        authenticated_suffix = (
            result.get("backend_used") == "local-browser" and
            isinstance(metadata, dict) and metadata.get("authenticated") is True and
            metadata.get("sourceURL") == result.get("url") and
            type(result.get("content_offset")) is int and result["content_offset"] > 0 and
            type(result.get("content_total_chars")) is int and
            result["content_total_chars"] >= result["content_offset"] + len(body) and
            type(result.get("reddit_reply_count")) is int and result["reddit_reply_count"] > 0 and
            type(result.get("reddit_ui_comment_nodes")) is int and bool(body.strip())
        )
        if not re.search(r"comments section|комментарии|\b0 comments\b", body, re.I) and not authenticated_suffix:
            return "missing"
        # Browser worker emits a DOM-backed count; other providers must expose
        # identifiable, substantive reply text rather than a comments heading.
        visible = len(re.findall(
            r"(?im)^\s*u/[a-z0-9_-]{2,30}\b[^\n]*\n(?:[^\n]*\n){0,2}?(?!\s*(?:\[deleted\]|\[removed\]|reply\b|share\b|\d+ more replies\b))\s*[^\n]{10,}",
            body,
        )) + ResilientExtractProvider._reddit_bare_reply_count(body)
        # The local worker already counted visible DOM-backed author/body pairs
        # and checked that each body occurs in its returned text. Reddit's
        # rendered text commonly omits the `u/` prefix and puts the bullet and
        # timestamp on separate lines, so do not reject that verified count.
        worker_count = result.get("reddit_reply_count")
        if (result.get("backend_used") == "local-browser" and
                type(worker_count) is int and worker_count > 0):
            visible = max(visible, worker_count)
        if "reddit_ui_certified" in result and result.get("backend_used") == "local-browser":
            if (result.get("partial") or result.get("coverage") == "partial"
                    or result.get("reddit_ui_certified") is not True
                    or type(result.get("reddit_ui_comment_nodes")) is not int
                    or result.get("reddit_ui_remaining_controls", 0)
                    or result.get("reddit_ui_pending_loaders", 0)
                    or result.get("reddit_ui_missing_bodies", 0)):
                return "partial" if visible else "missing"
            all_tombstones = (type(result.get("reddit_tombstone_count")) is int and
                              type(result.get("reddit_json_comment_nodes")) is int and
                              result["reddit_json_comment_nodes"] > 0 and
                              result["reddit_tombstone_count"] == result["reddit_json_comment_nodes"] and
                              result["reddit_ui_comment_nodes"] > 0)
            browser_empty = (result.get("reddit_ui_comment_nodes") == 0 and
                             result.get("reddit_ui_card_count") == 0 and
                             result.get("reddit_json_comment_nodes") == 0 and
                             result.get("reddit_reply_count") == 0 and
                             not result.get("remaining_more_replies") and
                             isinstance(metadata, dict) and metadata.get("authenticated") is True and
                             metadata.get("sourceURL") == result.get("url"))
            if visible or all_tombstones or browser_empty or (result.get("reddit_ui_comment_nodes") == 0 and
                           result.get("reddit_comment_count") == 0):
                return "full"
            return "missing"
        declared = result.get("reddit_comment_count")
        structured_zero = (
            result.get("backend_used") == "local-browser" and
            result.get("reddit_source") == "authenticated-json" and
            isinstance(metadata, dict) and metadata.get("authenticated") is True and
            metadata.get("sourceURL") == result.get("url") and
            result.get("coverage") == "full" and not result.get("partial") and
            result.get("reddit_reply_count") == 0 and declared == 0 and
            result.get("reddit_json_comment_nodes") == 0 and
            result.get("reddit_ui_comment_nodes") == 0 and
            result.get("reddit_ui_remaining_controls") == 0 and
            not result.get("remaining_more_replies") and not visible)
        if structured_zero:
            return "full"
        if not visible:
            return "missing"
        if (result.get("partial") or result.get("coverage") == "partial"
                or result.get("remaining_more_replies")
                or type(declared) is not int or declared > visible):
            return "partial"
        return "full" if declared == visible else "partial"

    @staticmethod
    def _not_found_status(result: Dict[str, Any]) -> Optional[int]:
        metadata = result.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        for value in (result.get("status_code"), result.get("status"),
                      metadata.get("statusCode"), metadata.get("status_code")):
            if str(value) in {"404", "410"}:
                return int(str(value))
        title = str(result.get("title") or "").strip().lower()
        opening = str(result.get("content") or "").strip().lower()[:160]
        if (title == "page not found · github pages"
                and re.match(r"^404\s*\n={3,}\s*\n\*\*file not found\*\*", opening)):
            return 404
        if title == "404 not found" and re.fullmatch(r"404 not found\s*(?:nginx\s*)?", opening):
            return 404
        return None

    @staticmethod
    def _fallback_reason(result: Dict[str, Any]) -> Optional[str]:
        title = str(result.get("title") or "").strip().lower()
        content = str(result.get("content") or "").strip()
        opening = content[:400].lower()
        source = urlparse(str(result.get("url") or ""))
        error = str(result.get("error") or "").lower()
        if (ResilientExtractProvider._not_found_status(result) is not None
                or re.match(r"http (?:404|410): not found\b", error)):
            return None  # A missing URL is not a challenge to send to a paid backend.
        if result.get("backend_used") == "local-browser" and result.get("human_action") in HUMAN_ACTION_KINDS:
            return f"human_action_{result['human_action']}"
        if (result.get("backend_used") == "local-browser"
                and re.match(r"browser (?:navigation )?http (?:401|403|404)\b", error)):
            # An explicit local-browser HTTP denial is policy evidence, whether
            # this was the first route or a later fallback. Do not bypass it.
            return None
        if source.hostname in {"ft.com", "www.ft.com"} and (
            title == "subscribe to read" or "subscribe to unlock this article" in content[:2000].lower()
        ):
            return "paywall"
        if any(marker in title or marker in opening for marker in _BOT_PAGE_MARKERS):
            return "bot_challenge_content"
        if "sorry, we're not able to serve your requests this quickly" in opening:
            return "rate_limit_shell"
        # Some rendered publishers return HTTP 200 with only their own anchor
        # while their article heading lives in the response metadata/title.
        # Match the structural shell, not the publisher hostname or exact URL.
        if (len(content) < 240 and len(title) >= 12 and re.fullmatch(
            r"\[\s*\.?\s*\]\(\s*https?://[^\s)]+\s*\)", content
        )):
            return "thin_page_shell"
        if (len(content) < 600 and len(title) >= 12 and
                re.search(r"(?im)^\s*(?:read|continue|view)\s+(?:more|reading|full (?:story|article))\s*$", content)):
            return "article_teaser"
        for marker in _RETRYABLE_ERROR_MARKERS:
            if marker in error:
                return marker
        if not error and not content:
            return "empty_content"
        raw_status = result.get("status_code", result.get("status"))
        try:
            status = int(raw_status) if raw_status is not None else 0
        except (TypeError, ValueError):
            status = 0
        if 400 <= status <= 599:
            return f"http_status_{status}"
        if ResilientExtractProvider._reddit_coverage(result) == "missing":
            return "reddit_comments_missing"
        parsed = urlparse(str(result.get("url") or ""))
        hostname = (parsed.hostname or "").lower()
        path = parsed.path.lower()
        if hostname in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"} and "/status/" in path:
            if "log in to x" in title or "sign in to x" in title:
                return "login_shell"
        if len(content) < 1200 and title in {
            "consent required", "cookie consent", "log in", "sign in", "log in to x / x",
        }:
            return "login_shell"
        return None

    @classmethod
    def _needs_browser_fallback(cls, result: Dict[str, Any]) -> bool:
        return cls._fallback_reason(result) is not None

    @staticmethod
    def _terminal_reason(result: Dict[str, Any]) -> str:
        error = str(result.get("error") or "").lower()
        code = result.get("error_code")
        if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            return code
        status = re.search(r"(?:browser (?:navigation )?)?http (\d{3})\b", error)
        if status:
            return f"http_status_{status.group(1)}"
        for code in ("navigation_timeout", "cdp_unavailable", "navigation_error"):
            if code in error:
                return code
        return "unclassified"

    @classmethod
    def _backend_fallback_reason(cls, result: Dict[str, Any]) -> Optional[str]:
        if result.get("blocked_by_policy"):
            return None
        reason = cls._fallback_reason(result)
        if reason is not None:
            return reason
        error = str(result.get("error") or "").lower()
        if (result.get("backend_used") == "local-browser" and error
                and not re.match(r"browser (?:navigation )?http (?:401|403|404)\b", error)):
            return "local_browser_transient"
        if error.startswith("brd_permanent") and "endpoint is not supported" in error:
            return "provider_unsupported"
        return None

    async def _recover_free_partial(self, urls, results, initial_failures, logged_outcomes, budget=None):
        if self._max_keyless_fallbacks_per_call == 0:
            return
        all_candidates = [
            index for index, item in enumerate(results)
            if index in initial_failures and item.get("error")
            and self._backend_fallback_reason(item) is not None
        ]
        if budget is not None:
            async with budget["lock"]:
                allowed = min(budget["remaining"], len(all_candidates))
                budget["remaining"] -= allowed
        else:
            allowed = min(self._max_keyless_fallbacks_per_call, len(all_candidates))
        candidates = all_candidates[:allowed]
        if not candidates:
            return
        adapter = self._free_rescue_adapter or FreeRescueAdapter()
        slots = asyncio.Semaphore(2)

        async def one(index):
            async with slots:
                try:
                    return await asyncio.to_thread(adapter.extract_many, [urls[index]])
                except Exception as exc:
                    logger.info("Free rescue failed for one URL: %s", type(exc).__name__)
                    return {}

        batches = await asyncio.gather(*(one(index) for index in candidates))
        rescued = {url: item for batch in batches for url, item in batch.items()}
        for index in candidates:
            url = urls[index]
            item = rescued.get(url)
            if not item or item.get("error") or not str(item.get("content") or "").strip():
                continue
            if item.get("url") != url or self._fallback_reason(item) is not None:
                continue
            previous = results[index]
            item["backend_used"] = str(item.get("backend_used") or "keyless-free")
            item["fallback_from"] = previous.get("backend_used")
            item["fallback_reason"] = self._backend_fallback_reason(previous)
            item["attempted_backends"] = [*previous.get("attempted_backends", []), item["backend_used"]]
            item["partial"] = True  # A free-ring text response does not certify full article coverage.
            item.setdefault("metadata", {}).update(
                original_url=url, sourceURL=url, coverage="unverified_fulltext",
                previous_error=str(previous.get("error") or "")[:300],
            )
            results[index] = item
            logged_outcomes.add(index)
            logger.warning(
                "Resilient extract fallback outcome=partial primary=%s "
                "fallback=%s fallback_reason=%s url=%s coverage=unverified_fulltext",
                initial_failures[index], item["backend_used"], item["fallback_reason"], url,
            )

    async def _upgrade_local_partial(self, urls, results, budget=None):
        """Try the original public URL once through configured free sources, never a paid route."""
        if not self._max_keyless_fallbacks_per_call:
            return
        from utils.url_safety import is_safe_url, sensitive_query_param_name

        candidates = []
        for index, (url, item) in enumerate(zip(urls, results)):
            parsed = urlparse(url)
            origin_meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            if (item.get("backend_used") != "local-browser" or item.get("error")
                    or item.get("blocked_by_policy") or item.get("human_action")
                    or item.get("fallback_reason") == "authenticated_session_failed_anonymous_fallback"
                    or item.get("authenticated") is True or origin_meta.get("authenticated") is True
                    or item.get("url") != url
                    or any(value != url for value in (origin_meta.get("sourceURL"), origin_meta.get("finalURL")) if value)
                    or not (item.get("partial") or item.get("coverage") in {"partial", "unverified"})
                    or not str(item.get("content") or "").strip()
                    or self._fallback_reason(item) is not None
                    or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                    or self._requires_auth(url) or _is_reddit_url(url)
                    or sensitive_query_param_name(url) is not None or not is_safe_url(url)):
                continue
            candidates.append(index)
        if budget is not None:
            async with budget["lock"]:
                count = min(budget["remaining"], len(candidates))
                budget["remaining"] -= count
        else:
            count = min(self._max_keyless_fallbacks_per_call, len(candidates))
        adapter = self._free_rescue_adapter or FreeRescueAdapter()
        for index in candidates[:count]:
            url, previous = urls[index], results[index]
            try:
                rows = await asyncio.wait_for(asyncio.to_thread(adapter.extract_many, [url]), timeout=35)
            except Exception as exc:
                logger.info("Free article upgrade failed: %s", type(exc).__name__)
                continue
            row = rows.get(url) if isinstance(rows, dict) else None
            if not isinstance(row, dict):
                continue
            backend = str(row.get("backend_used") or "keyless-free")
            previous.setdefault("attempted_backends", ["local-browser"]).append(backend)
            metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            original_meta = previous.get("metadata") if isinstance(previous.get("metadata"), dict) else {}
            # A redirect, signed-in claim, shell or different article is not an upgrade.
            if (not backend.startswith("keyless-") or row.get("url") != url or row.get("error")
                    or row.get("authenticated") is True or metadata.get("authenticated") is True
                    or original_meta.get("authenticated") is True
                    or any(value != url for value in (metadata.get("sourceURL"), metadata.get("finalURL")) if value)
                    or self._fallback_reason(row) is not None):
                continue
            title = lambda value: " ".join(re.findall(r"\w+", str(value or "").casefold()))
            old_title, new_title = title(previous.get("title")), title(row.get("title"))
            old_text = str(previous["content"])
            new_text = str(row.get("content") or "")
            old_words = re.findall(r"\w+", old_text.casefold())
            new_words = re.findall(r"\w+", new_text.casefold())
            opening_windows = {tuple(old_words[pos:pos + 12]) for pos in range(len(old_words) - 11)}
            if (not old_title or old_title != new_title or len(old_words) < 20
                    or len(new_text) < len(old_text) + 100
                    or len(new_text) < len(old_text) * 1.25
                    or not any(tuple(new_words[start:start + 12]) in opening_windows
                               for start in range(len(new_words) - 11))):
                continue
            row["backend_used"] = backend
            row["fallback_from"] = "local-browser"
            row["fallback_reason"] = "incomplete_local_browser"
            row["attempted_backends"] = list(previous["attempted_backends"])
            row["partial"] = True  # Identity and added text do not attest complete article coverage.
            row["metadata"] = {**metadata, "original_url": url, "sourceURL": url,
                               "coverage": "unverified_fulltext", "previous_coverage": previous.get("coverage")}
            results[index] = row

    async def extract(self, urls: List[str], **kwargs) -> List[Dict[str, Any]]:
        browser_budget = {"remaining": self._max_browser_fallbacks_per_call, "lock": asyncio.Lock()}
        free_budget = {"remaining": self._max_keyless_fallbacks_per_call, "lock": asyncio.Lock()}
        ozon_budget = {"remaining": 2, "lock": asyncio.Lock()}
        raw_budget = asyncio.Semaphore(4)

        async def one(url):
            try:
                if _github_raw_target(url) and not self.requires_authenticated_origin(url):
                    async with raw_budget:
                        return await asyncio.wait_for(asyncio.to_thread(_github_raw_read, url),
                                                      timeout=min(8, self._per_url_timeout_seconds))
                rows = await asyncio.wait_for(
                    self._extract_batch([url], _browser_budget=browser_budget,
                                        _free_budget=free_budget, _ozon_budget=ozon_budget, **kwargs),
                    timeout=self._per_url_timeout_seconds,
                )
                return rows[0]
            except asyncio.TimeoutError:
                logger.warning(
                    "Resilient extract fallback outcome=failed primary=%s "
                    "fallback=deadline terminal_reason=timeout url=%s",
                    self._primary_backend, url,
                )
                return {"url": url, "title": "", "content": "",
                        "error": f"Per-URL extraction timeout after {self._per_url_timeout_seconds:g}s",
                        "backend_used": "none", "attempted_backends":
                        ["local-browser"] if _is_reddit_url(url) and not _is_reddit_atom_url(url)
                        else [] if _is_reddit_atom_url(url) else [self._primary_backend]}

        results = list(await asyncio.gather(*(one(url) for url in urls)))
        for item in results:
            if item.get('backend_used') == 'github-raw-direct':
                item.setdefault('coverage', 'unverified')
                continue
            shell_reason = self._fallback_reason(item)
            if shell_reason in {"rate_limit_shell", "thin_page_shell", "login_shell", "article_teaser", "paywall"}:
                item["content"] = ""
                item["raw_content"] = ""
                item["error"] = f"No readable page content ({shell_reason})"
            # A visible post is not a completed conversation. X commonly
            # renders only a few replies beside a login wall; neither body
            # length nor a provider's generic 'full' attests the reply census.
            source = urlparse(str(item.get("url") or ""))
            if (source.hostname in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}
                    and re.fullmatch(r"/[^/]+/status/\d+/?", source.path, re.I)
                    and not item.get("error") and str(item.get("content") or "").strip()
                    and self._x_coverage(item) != "full"):
                item["partial"] = True
                item["coverage"] = "unverified"
            metadata = item.get("metadata")
            if isinstance(metadata, dict) and metadata.get("coverage") in {
                "incomplete_article", "incomplete_catalog",
            }:
                item["partial"] = True
            error = str(item.get("error") or "").lower()
            policy_denial = bool(item.get("blocked_by_policy")) or bool(
                item.get("backend_used") == "local-browser" and
                re.match(r"browser (?:navigation )?http (?:401|403)\b", error))
            reddit = self._reddit_coverage(item) if not error else None
            if reddit == "partial":
                item["partial"] = True
            if policy_denial:
                coverage = "blocked"
            elif error or reddit == "missing":
                coverage = "unverified"
            elif reddit is not None:
                coverage = reddit
            elif item.get("partial"):
                coverage = "unverified" if item.get("coverage") == "unverified" else "partial"
            else:
                # Keep the provider's explicit uncertainty, but preserve
                # pre-existing full-result semantics for ordinary validated
                # non-Reddit pages. Otherwise every article becomes an
                # uncacheable "unverified" result after this migration.
                coverage = "unverified" if item.get("coverage") == "unverified" else "full"
            item["coverage"] = coverage
        for url, item in zip(urls, results):
            coverage = item["coverage"]
            if item.get("error") or not str(item.get("content") or "").strip() or coverage == "blocked":
                outcome = "failed"
            elif coverage != "full" or item.get("partial"):
                outcome = "partial"
            else:
                outcome = "success"
            attempted = item.get("attempted_backends")
            primary = attempted[0] if isinstance(attempted, list) and attempted else self._primary_backend
            logger.log(
                logging.WARNING if outcome != "success" else logging.INFO,
                "Resilient extract final outcome=%s primary=%s backend=%s "
                "coverage=%s url_id=%s host=%s terminal_reason=%s",
                outcome, primary, item.get("backend_used") or "none", coverage,
                hashlib.sha256(url.encode()).hexdigest()[:16], urlparse(url).hostname or "unknown",
                self._terminal_reason(item) if outcome == "failed" else "none",
            )
        return results

    async def _extract_reddit_only(self, url: str, **kwargs) -> Dict[str, Any]:
        """Never send Reddit (including RSS) into the multi-backend rescue pipeline."""
        def refused(message: str, attempted=None):
            return {"url": url, "title": "", "content": "", "error": message,
                    "backend_used": "local-browser" if attempted else "none",
                    "attempted_backends": attempted or []}

        if _is_reddit_atom_url(url):
            return refused("Reddit RSS is not supported by web_extract: anonymous Atom access is disabled. "
                           "Use the signed-in browser-backed collector at "
                           "$HERMES_HOME/scripts/reddit_weekly_archive.py instead.")
        if self._secondary_backend != "local-browser":
            return refused("Reddit requires the configured local-browser secondary provider; no anonymous fallback")
        try:
            local = self._resolve_secondary_provider()
        except Exception as exc:
            logger.warning("Reddit local-browser resolution failed: %s", type(exc).__name__)
            return refused("Reddit local-browser secondary provider unavailable")
        if local is None or getattr(local, "name", None) != "local-browser":
            return refused("Reddit local-browser secondary provider unavailable")

        item = (await self._call_provider(local, [url], **kwargs))[0]
        item.setdefault("attempted_backends", ["local-browser"])
        if item.get("backend_used") not in (None, "local-browser"):
            return refused("Reddit extraction returned a non-local backend", ["local-browser"])
        item["backend_used"] = "local-browser"
        metadata = item.get("metadata")
        final_url = str((metadata.get("sourceURL") if isinstance(metadata, dict) else None)
                        or item.get("url") or "")
        final = urlparse(final_url)
        requested = urlparse(url)
        if (not _is_reddit_url(final_url) or
                ("/comments/" in requested.path.lower() and "/comments/" not in final.path.lower())):
            return refused("Reddit local browser redirected outside the requested thread", ["local-browser"])
        if not item.get("error") and (
                not str(item.get("content") or "").strip()
                or self._fallback_reason(item) is not None
                or self._reddit_coverage({**item, "url": url}) == "missing"
        ):
            item["error"] = "Reddit local browser returned no usable authenticated content"
            item["content"] = ""
        return item

    async def _anonymous_after_ticket(self, url: str, **kwargs) -> tuple[Optional[Dict[str, Any]], List[str]]:
        """Only isolated/public backends may run after a persisted auth ticket."""
        attempted: List[str] = []
        ephemeral = (self._regional_browser_adapter if isinstance(
            self._regional_browser_adapter, EphemeralOzonAdapter) else
            EphemeralOzonAdapter() if self._regional_browser_adapter is None
            and self._regional_browser_host == "local" else None)
        if _is_ozon_browser_url(url) and ephemeral is not None:
            attempted.append("regional-browser")
            try:
                row = (await asyncio.to_thread(ephemeral.extract_many, [url]))[url]
            except (OSError, ValueError, KeyError, TypeError):
                row = {}
            metadata = row.get("metadata") or {}
            if (row.get("content") and not row.get("error") and
                    metadata.get("route") == "kz-local-ozon-ephemeral" and
                    metadata.get("authenticated") is not True and row.get("authenticated") is not True):
                return row, attempted
        seen: set[int] = set()
        for provider in (self._resolve_primary_provider(), self._resolve_secondary_provider(),
                         self._resolve_tertiary_provider()):
            if provider is None or id(provider) in seen:
                continue
            seen.add(id(provider))
            name = getattr(provider, "name", "")
            if name not in {"firecrawl", "brightdata-unlocker"}:
                continue
            attempted.append(name)
            row = (await self._call_provider(provider, [url], **kwargs))[0]
            metadata = row.get("metadata") or {}
            if (row.get("error") or not str(row.get("content") or "").strip() or
                    metadata.get("authenticated") is True or row.get("authenticated") is True or
                    row.get("backend_used") in {"local-browser", "regional-browser"} or
                    self._fallback_reason(row) is not None):
                continue
            row.setdefault("backend_used", name)
            return row, attempted
        return None, attempted

    async def _extract_news_publisher(self, original: str, destination: str, *,
                                      prior_attempts=None, **kwargs) -> Dict[str, Any]:
        """Fetch a Google News handoff as an independent public publisher URL."""
        from utils.url_safety import is_safe_url, sensitive_query_param_name
        attempted = prior_attempts if prior_attempts in (["local-browser"], ["local-browser", "local-browser"]) else ["local-browser"]
        target = urlparse(destination)
        if (target.scheme != "https" or not target.hostname or target.username or target.password
                or len(destination) > 2048 or self._requires_auth(destination)
                or sensitive_query_param_name(destination) is not None or not is_safe_url(destination)):
            return {"url": original, "title": "", "content": "",
                    "error": "Google News publisher URL is not a safe public destination",
                    "attempted_backends": attempted}
        attempted = list(attempted)
        seen = set()
        for provider in (self._resolve_primary_provider(), self._resolve_secondary_provider()):
            name = getattr(provider, "name", "")
            if name not in {"firecrawl", "local-browser"} or name in seen:
                continue
            seen.add(name)
            attempted.append(name)
            row = (await self._call_provider(provider, [destination], **kwargs))[0]
            raw_meta = row.get("metadata")
            metadata = raw_meta if isinstance(raw_meta, dict) else {}
            final = str(metadata.get("finalURL") or metadata.get("sourceURL") or row.get("url") or "")
            identities = (row.get("url"), metadata.get("sourceURL"))
            final_host = urlparse(final).hostname
            valid = (destination in identities and final_host == target.hostname and
                     urlparse(final).scheme == "https" and not self._requires_auth(final)
                     and is_safe_url(final))
            body = str(row.get("content") or "").strip()
            if (not valid or row.get("error") or not body or self._fallback_reason(row) is not None):
                continue
            uncertain = bool(row.get("partial") or row.get("coverage") in {"partial", "unverified"})
            return {
                "url": original, "title": str(row.get("title") or ""),
                "content": f"[Hermes: Google News resolved to public publisher {final}]\n\n{body}",
                "backend_used": name, "fallback_from": "local-browser",
                "fallback_reason": "google_news_publisher_handoff",
                "attempted_backends": attempted,
                **({"partial": True} if uncertain else {}),
                "metadata": {"sourceURL": original, "finalURL": final,
                             "authenticated": False, "route": "google-news-public-publisher"},
            }
        return {"url": original, "title": "", "content": "",
                "error": "Google News publisher resolved but no public article body was retrieved",
                "attempted_backends": attempted}

    async def _extract_authenticated_only(self, url: str, **kwargs) -> Dict[str, Any]:
        """Require an attested persistent-browser session; never substitute public content."""
        parsed = urlparse(url)
        if (parsed.scheme != "https" or parsed.username or parsed.password or
                not parsed.hostname or parsed.hostname.endswith(".") or "%" in parsed.hostname or
                parsed.port not in (None, 443)):
            return {"url": url, "title": "", "content": "",
                    "error": "Authenticated extraction requires canonical HTTPS without URL credentials",
                    "backend_used": "none", "attempted_backends": []}
        ozon = _is_ozon_browser_url(url)
        backend = "regional-browser" if ozon else "local-browser"
        item: Dict[str, Any] = {"url": url, "title": "", "content": "",
                                "error": "Authenticated browser route unavailable"}
        if ozon:
            if self._regional_browser_host == "local" or self._regional_browser_adapter is not None:
                try:
                    adapter = self._regional_browser_adapter or AuthenticatedOzonAdapter()
                    rows = await asyncio.to_thread(adapter.extract_many, [url])
                    item = rows.get(url) or item
                except (ValueError, ImportError, OSError):
                    # No browser binding or safe lease: not a login failure or fallback grant.
                    return {**item, "backend_used": "none", "attempted_backends": []}
                except Exception as exc:
                    logger.warning("Authenticated Ozon route failed: %s", type(exc).__name__)
        else:
            provider = self._resolve_secondary_provider()
            if provider is not None and getattr(provider, "name", None) == "local-browser":
                item = (await self._call_provider(provider, [url], **kwargs))[0]
                if (item.get("error") and not item.get("human_action") and
                        item.get("error_code") in {"tab_ownership_unavailable", "worker_spawn_error",
                                                   "worker_error", "navigation_timeout",
                                                   "navigation_error", "cdp_unavailable",
                                                   "news_unresolved"}):
                    item["backend_used"] = backend
                    item.setdefault("attempted_backends", [backend])
                    return item
        if (parsed.hostname == "news.google.com" and
                re.fullmatch(r"/rss/articles/[^/]+/?", parsed.path) and
                item.get("error_code") == "publisher_handoff"):
            return await self._extract_news_publisher(
                url, str(item.get("resolved_url") or ""),
                prior_attempts=item.get("attempted_backends"), **kwargs)
        # A missing URL is not an authentication failure. Preserve the browser's
        # 404/410 and do not create a site-wide login ticket or fall back to an
        # anonymous extractor, which could confuse account and public content.
        missing = self._not_found_status(item)
        if missing is None and item.get("error") and not item.get("human_action"):
            reason = self._terminal_reason(item)
            if reason in {"http_status_404", "http_status_410"}:
                missing = int(reason.removeprefix("http_status_"))
        if missing in {404, 410} and item.get("error") and not item.get("human_action"):
            return {"url": url, "title": "", "content": "",
                    "error": str(item["error"]), "error_code": f"http_status_{missing}",
                    "backend_used": backend, "attempted_backends": [backend]}
        meta = item.get("metadata")
        verified = (not item.get("error") and str(item.get("content") or "").strip()
                    and isinstance(meta, dict) and meta.get("authenticated") is True
                    and self._requires_auth(str(item.get("url") or "")))
        if not verified:
            action = item.get("human_action")
            # Lease sweep/cleanup failures are results, not just exceptions. Only
            # an explicit account verdict permits a ticket on the Ozon route.
            if ozon and action not in HUMAN_ACTION_KINDS:
                return {"url": url, "title": "", "content": "",
                        "error": str(item.get("error") or "Authenticated session not verified"),
                        "backend_used": backend, "attempted_backends": [backend]}
            if action not in HUMAN_ACTION_KINDS:
                action = "auth_unavailable"
            item = {"url": url, "title": "", "content": "",
                    "error": str(item.get("error") or "Authenticated session not verified"),
                    "human_action": action}
            ticket_recorded = False
            if (notify := self._notice_sink()) is not None:
                try:
                    await asyncio.wait_for(asyncio.to_thread(
                        notify, url, action), timeout=0.8)
                    # False from enqueue means either an existing issue OR a
                    # rejected URL. A successful call alone cannot distinguish
                    # those cases; only readback of the exact site/kind can.
                    outbox = getattr(notify, "__self__", None)
                    verifier = getattr(outbox, "has_active_ticket", None)
                    # A private notice alone must never authorize anonymous rescue.
                    if notify is self._human_action_notifier and callable(verifier):
                        ticket_recorded = bool(await asyncio.wait_for(
                            asyncio.to_thread(verifier, url, action), timeout=0.8))
                except Exception as exc:
                    logger.warning("Auth failure ticket enqueue failed: %s", type(exc).__name__)
            if ticket_recorded:
                public, public_attempts = await self._anonymous_after_ticket(url, **kwargs)
                attempts = [backend, *public_attempts]
                if public is not None:
                    public["attempted_backends"] = attempts
                    public["fallback_from"] = backend
                    public["fallback_reason"] = "authenticated_session_failed_anonymous_fallback"
                    public["metadata"] = {**(public.get("metadata") or {}),
                                          "authenticated": False, "auth_fallback": "anonymous"}
                    public["partial"] = True  # Anonymous content cannot attest the account view.
                    return public
                item["attempted_backends"] = attempts
        item["backend_used"] = backend
        item.setdefault("attempted_backends", [backend])
        return item

    async def _extract_batch(self, urls: List[str], *, _browser_budget=None, _free_budget=None,
                             _ozon_budget=None, **kwargs) -> List[Dict[str, Any]]:
        if any(_is_reddit_url(url) for url in urls):
            # extract() dispatches one URL at a time; guard direct batch callers too.
            return [await self._extract_reddit_only(url, **kwargs) if _is_reddit_url(url)
                    else (await self._extract_batch([url], _browser_budget=_browser_budget,
                                                    _free_budget=_free_budget,
                                                    _ozon_budget=_ozon_budget, **kwargs))[0]
                    for url in urls]
        if any(self._requires_auth(url) for url in urls):
            return [await self._extract_authenticated_only(url, **kwargs)
                    if self._requires_auth(url) else
                    (await self._extract_batch([url], _browser_budget=_browser_budget,
                                               _free_budget=_free_budget,
                                               _ozon_budget=_ozon_budget, **kwargs))[0]
                    for url in urls]
        pending_results: List[Optional[Dict[str, Any]]] = [None] * len(urls)
        primary_provider = self._resolve_primary_provider()
        secondary_provider = self._resolve_secondary_provider()
        tertiary_provider = self._resolve_tertiary_provider()
        preferred_failures: Dict[int, Dict[str, Any]] = {}
        ozon_first = [index for index, url in enumerate(urls)
                      if pending_results[index] is None and _is_ozon_browser_url(url)
                      and (self._regional_browser_host == "local" or self._regional_browser_adapter)][:2]
        if ozon_first and _ozon_budget is not None:
            async with _ozon_budget["lock"]:
                allowed = min(_ozon_budget["remaining"], len(ozon_first))
                _ozon_budget["remaining"] -= allowed
            ozon_first = ozon_first[:allowed]
        if ozon_first:
            regional_browser = self._regional_browser_adapter or EphemeralOzonAdapter()
            try:
                regional_browser_results = await asyncio.to_thread(
                    regional_browser.extract_many, [urls[index] for index in ozon_first])
            except Exception as exc:
                logger.info("Regional browser route failed: %s", type(exc).__name__)
                regional_browser_results = {}
            for index in ozon_first:
                item = regional_browser_results.get(urls[index]) or {
                    "url": urls[index], "title": "", "content": "", "error": "Regional browser returned no result"}
                item.setdefault("backend_used", "regional-browser")
                item.setdefault("attempted_backends", ["regional-browser"])
                if (item.get("error") or not _is_ozon_browser_url(str(item.get("url") or ""))
                        or self._fallback_reason(item) is not None):
                    preferred_failures[index] = item
                else:
                    pending_results[index] = item
        regional_first = [
            index for index, url in enumerate(urls)
            if pending_results[index] is None and self._prefers_regional(url)
            and (self._regional_fetch_host or self._regional_fetch_adapter)
        ]
        if regional_first:
            regional = self._regional_fetch_adapter or RegionalFetchAdapter(host=self._regional_fetch_host)
            regional_results = await asyncio.to_thread(
                regional.extract_many, [urls[index] for index in regional_first]
            )
            for index in regional_first:
                item = regional_results.get(urls[index]) or {
                    "url": urls[index], "title": "", "content": "", "error": "Regional route returned no result",
                }
                item.setdefault("backend_used", "regional-fetch")
                item.setdefault("attempted_backends", ["regional-fetch"])
                if item.get("error") or self._fallback_reason(item) is not None:
                    preferred_failures[index] = item
                else:
                    pending_results[index] = item
        tertiary_first = [
            index for index, url in enumerate(urls)
            if pending_results[index] is None and tertiary_provider is not None
            and self._tertiary_backend not in {self._primary_backend, self._secondary_backend, self.name}
            and not (secondary_provider is not None and self._prefers_secondary(url))
            and self._prefers_tertiary(url)
        ]
        if tertiary_first:
            preferred = await self._call_provider(
                tertiary_provider, [urls[index] for index in tertiary_first], **kwargs
            )
            for index, item in zip(tertiary_first, preferred):
                item.setdefault("backend_used", self._tertiary_backend)
                item.setdefault("attempted_backends", [self._tertiary_backend])
                if item.get("error") or self._fallback_reason(item) is not None:
                    preferred_failures[index] = item
                else:
                    pending_results[index] = item
        if primary_provider is None:
            for index, url in enumerate(urls):
                if pending_results[index] is None:
                    pending_results[index] = preferred_failures.get(index) or {
                        "url": url, "title": "", "content": "",
                        "error": f"Primary extract backend '{self._primary_backend}' is unavailable",
                    }
                item = pending_results[index]
                assert item is not None
                item.setdefault("attempted_backends", [item.get("backend_used") or self._primary_backend])
            return [item for item in pending_results if item is not None]
        primary_indexes = []
        secondary_indexes = []
        for index, url in enumerate(urls):
            if pending_results[index] is not None:
                continue
            if secondary_provider is not None and self._prefers_secondary(url):
                secondary_indexes.append(index)
            else:
                primary_indexes.append(index)

        if primary_indexes:
            primary_results = await self._call_provider(
                primary_provider,
                [urls[index] for index in primary_indexes],
                **kwargs,
            )
            for index, item in zip(primary_indexes, primary_results):
                item.setdefault("backend_used", self._primary_backend)
                pending_results[index] = item
        if secondary_indexes:
            secondary_results = await self._call_provider(
                secondary_provider,
                [urls[index] for index in secondary_indexes],
                **kwargs,
            )
            for index, item in zip(secondary_indexes, secondary_results):
                item.setdefault("backend_used", self._secondary_backend)
                pending_results[index] = item

        for index, previous in preferred_failures.items():
            item = pending_results[index]
            if item is None:
                continue
            initial_backend = str(previous.get("backend_used") or "regional-fetch")
            selected_backend = str(item.get("backend_used") or self._primary_backend)
            item["attempted_backends"] = [initial_backend, selected_backend]
            item["fallback_from"] = initial_backend
            item["fallback_reason"] = self._backend_fallback_reason(previous) or "preferred_route_failed"
            if previous.get("error"):
                item.setdefault("metadata", {})["previous_error"] = str(previous["error"])

        completed_results: List[Dict[str, Any]] = []
        for index, item in enumerate(pending_results):
            result = item or {
                "url": urls[index],
                "title": "",
                "content": "",
                "error": "Extraction backend returned no result",
                "backend_used": self._primary_backend,
            }
            result.setdefault("attempted_backends", [result["backend_used"]])
            completed_results.append(result)
        results = completed_results

        for item in results:
            item.setdefault("fallback_from", None)
            item.setdefault("fallback_reason", None)

        initial_failures = {
            index: str((preferred_failures.get(index) or item).get("backend_used") or self._primary_backend)
            for index, item in enumerate(results)
            if index in preferred_failures or item.get("error") or self._fallback_reason(item) is not None
        }
        logged_outcomes = set()
        for index in preferred_failures:
            item = results[index]
            if not item.get("error") and str(item.get("content") or "").strip() and self._fallback_reason(item) is None:
                logged_outcomes.add(index)
                logger.warning(
                    "Resilient extract fallback outcome=%s primary=%s "
                    "fallback=%s fallback_reason=%s url=%s",
                    "partial" if item.get("partial") else "success",
                    preferred_failures[index].get("backend_used"),
                    item.get("backend_used"),
                    item.get("fallback_reason") or "preferred_route_failed", urls[index],
                )

        def log_remaining_failures() -> None:
            for index, backend in initial_failures.items():
                if index not in logged_outcomes:
                    logger.warning(
                        "Resilient extract fallback outcome=failed primary=%s "
                        "fallback=%s fallback_reason=%s terminal_reason=%s url=%s error=%s",
                        backend,
                        results[index].get("backend_used") or "none",
                        results[index].get("fallback_reason") or "unclassified",
                        self._terminal_reason(results[index]),
                        urls[index],
                        str(results[index].get("error") or "unusable content")[:300],
                    )

        backend_fallback_groups = []
        primary_fallbacks = []
        secondary_fallbacks = []
        for index, item in enumerate(results):
            reason = self._backend_fallback_reason(item)
            if reason is None:
                continue
            used = str(item.get("backend_used") or "")
            if used == self._primary_backend and secondary_provider is not None:
                primary_fallbacks.append((index, reason))
            elif used == self._secondary_backend and primary_provider is not None:
                secondary_fallbacks.append((index, reason))
        if primary_fallbacks:
            backend_fallback_groups.append(
                (secondary_provider, self._secondary_backend, primary_fallbacks)
            )
        if secondary_fallbacks:
            backend_fallback_groups.append(
                (primary_provider, self._primary_backend, secondary_fallbacks)
            )

        for fallback_provider, fallback_backend, indexed_reasons in backend_fallback_groups:
            fallback_urls = [urls[index] for index, _reason in indexed_reasons]
            fallback_results = await self._call_provider(
                fallback_provider, fallback_urls, **kwargs
            )
            for (index, original_reason), fallback_result in zip(
                indexed_reasons, fallback_results
            ):
                original = results[index]
                original_backend = str(original.get("backend_used") or "")
                original_error = str(original.get("error") or "").strip()
                fallback_result.setdefault("backend_used", fallback_backend)
                fallback_result["fallback_from"] = original_backend
                fallback_result["fallback_reason"] = original_reason
                fallback_result["attempted_backends"] = [
                    *original.get("attempted_backends", [original_backend]),
                    *([fallback_backend, fallback_backend]
                      if fallback_result.get("attempted_backends") == [fallback_backend, fallback_backend]
                      else [fallback_backend]),
                ]
                if original_error:
                    # Keep provenance while the latest error owns retry classification.
                    fallback_result.setdefault("metadata", {})["previous_error"] = original_error
                if (
                    not fallback_result.get("error")
                    and str(fallback_result.get("content") or "").strip()
                    and self._fallback_reason(fallback_result) is None
                ):
                    logged_outcomes.add(index)
                    logger.warning(
                        "Resilient extract fallback outcome=%s primary=%s "
                        "fallback=%s fallback_reason=%s url=%s",
                        "partial" if fallback_result.get("partial") else "success",
                        initial_failures.get(index, original_backend),
                        fallback_backend,
                        original_reason,
                        urls[index],
                    )
                results[index] = fallback_result

        if tertiary_provider is not None and self._tertiary_backend not in {
            self._primary_backend, self._secondary_backend, self.name
        }:
            tertiary_retries = [
                (index, reason)
                for index, item in enumerate(results)
                if (index not in preferred_failures
                    or preferred_failures[index].get("backend_used") != self._tertiary_backend)
                and (reason := self._backend_fallback_reason(item)) is not None
                and reason not in {"rate_limit_shell", "thin_page_shell", "article_teaser", "login_shell"}
            ]
            if tertiary_retries:
                tertiary_urls = [urls[index] for index, _reason in tertiary_retries]
                tertiary_results = await self._call_provider(tertiary_provider, tertiary_urls, **kwargs)
                for (index, reason), fallback_result in zip(tertiary_retries, tertiary_results):
                    original = results[index]
                    previous_backend = str(original.get("backend_used") or self._primary_backend)
                    fallback_result.setdefault("backend_used", self._tertiary_backend)
                    fallback_result["fallback_from"] = previous_backend
                    fallback_result["fallback_reason"] = reason
                    fallback_result["attempted_backends"] = [
                        *original.get("attempted_backends", [previous_backend]),
                        self._tertiary_backend,
                    ]
                    if original.get("error"):
                        fallback_result.setdefault("metadata", {})["previous_error"] = str(original["error"])
                    if (not fallback_result.get("error")
                            and str(fallback_result.get("content") or "").strip()
                            and self._fallback_reason(fallback_result) is None):
                        logged_outcomes.add(index)
                        logger.warning(
                            "Resilient extract fallback outcome=%s primary=%s "
                            "fallback=%s fallback_reason=%s url=%s",
                            "partial" if fallback_result.get("partial") else "success",
                            initial_failures.get(index, self._primary_backend),
                            self._tertiary_backend, reason, urls[index],
                        )
                    results[index] = fallback_result

        for index, url in enumerate(urls):
            if index not in initial_failures or results[index].get("blocked_by_policy") or (
                self._fallback_reason(results[index]) is None
                and not results[index].get("error")
            ):
                continue
            recovered = await self._recover_reuters_syndication(url, results[index], secondary_provider)
            if recovered is not None:
                results[index] = recovered
                logged_outcomes.add(index)
                logger.warning(
                    "Resilient extract fallback outcome=partial primary=%s "
                    "fallback=syndication fallback_reason=%s url=%s source_url=%s",
                    initial_failures[index], recovered["fallback_reason"], url,
                    recovered["metadata"]["syndicated_url"],
                )
                continue
            preview = await self._recover_ft_preview(url, results[index], secondary_provider)
            if preview is not None:
                results[index] = preview
                logged_outcomes.add(index)
                logger.warning(
                    "Resilient extract fallback outcome=partial primary=%s "
                    "fallback=search-preview fallback_reason=%s url=%s coverage=search_snippet_only",
                    initial_failures[index], preview["fallback_reason"], url,
                )

        all_candidates = [
            (
                index,
                item.get("url") or urls[index],
                self._fallback_reason(item),
            )
            for index, item in enumerate(results)
            if self._needs_browser_fallback(item)
        ]
        if _browser_budget is not None:
            async with _browser_budget["lock"]:
                allowed = min(_browser_budget["remaining"], len(all_candidates))
                _browser_budget["remaining"] -= allowed
        else:
            allowed = min(self._max_browser_fallbacks_per_call, len(all_candidates))
        candidates = all_candidates[:allowed]
        skipped = all_candidates[allowed:]
        logger.info(
            "Resilient extract primary=%s urls=%d retryable=%d browser_attempts=%d skipped=%d",
            self._primary_backend,
            len(urls),
            len(all_candidates),
            len(candidates),
            len(skipped),
        )
        for index, _url, reason in skipped:
            original = str(results[index].get("error") or f"Extraction rejected: {reason}")
            if self._max_browser_fallbacks_per_call == 0:
                skip_reason = "managed Browser Use disabled (limit 0)"
            else:
                skip_reason = f"per-call fallback limit {self._max_browser_fallbacks_per_call} reached"
            results[index]["error"] = f"{original}; browser fallback skipped: {skip_reason}"
            results[index]["fallback_reason"] = reason
            if self._max_keyless_fallbacks_per_call == 0:
                logged_outcomes.add(index)
                logger.warning(
                    "Resilient extract fallback outcome=failed primary=%s "
                    "fallback=skipped fallback_reason=%s url=%s error=%s",
                    self._primary_backend,
                    reason,
                    _url,
                    results[index]["error"],
                )
        if not candidates:
            await self._recover_free_partial(urls, results, initial_failures, logged_outcomes, _free_budget)
            await self._upgrade_local_partial(urls, results, _free_budget)
            log_remaining_failures()
            return results

        browser_adapter = self._browser_adapter or BrowserFallbackAdapter()
        recovered = await asyncio.to_thread(
            browser_adapter.extract_many,
            [url for _, url, _reason in candidates],
        )
        for index, url, reason in candidates:
            browser_result = recovered.get(url)
            if browser_result and not browser_result.get("error"):
                browser_result.update(
                    {
                        "backend_used": "browser-use",
                        "fallback_from": results[index].get("backend_used"),
                        "fallback_reason": reason,
                        "attempted_backends": [
                            *results[index].get("attempted_backends", []),
                            "browser-use",
                        ],
                    }
                )
                results[index] = browser_result
                logged_outcomes.add(index)
                logger.warning(
                    "Resilient extract fallback outcome=success primary=%s "
                    "fallback=browser-use fallback_reason=%s url=%s",
                    self._primary_backend,
                    reason,
                    url,
                )
            elif browser_result:
                primary_error = str(results[index].get("error") or "Extraction returned empty content")
                browser_error = str(browser_result.get("error") or "Browser fallback failed")
                results[index]["error"] = f"{primary_error}; {browser_error}"
                results[index]["fallback_from"] = self._primary_backend
                results[index]["fallback_reason"] = reason
                logged_outcomes.add(index)
                logger.warning(
                    "Resilient extract fallback outcome=failed primary=%s "
                    "fallback=browser-use fallback_reason=%s url=%s error=%s",
                    self._primary_backend,
                    reason,
                    url,
                    browser_error,
                )
            else:
                logged_outcomes.add(index)
                logger.warning(
                    "Resilient extract fallback outcome=failed primary=%s "
                    "fallback=browser-use fallback_reason=%s url=%s error=missing_browser_result",
                    self._primary_backend,
                    reason,
                    url,
                )
        await self._recover_free_partial(urls, results, initial_failures, logged_outcomes, _free_budget)
        await self._upgrade_local_partial(urls, results, _free_budget)
        log_remaining_failures()
        return results
