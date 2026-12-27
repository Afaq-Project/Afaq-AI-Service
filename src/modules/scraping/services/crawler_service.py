# [OMA-W005-T012] [OMA-W005-T013] CrawlerService: Playwright browser lifecycle manager and DOM processor

import asyncio
import contextlib
import gc
import inspect
import ipaddress
import logging
import re
import shutil
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

import httpx
from bs4 import BeautifulSoup, FeatureNotFound, Tag
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Response,
    Route,
    async_playwright,
)

from src.modules.core.config.settings import Settings, get_settings
from src.modules.scraping.exceptions import (
    ERR_ACCESS_CHALLENGE_BLOCKED,
    ERR_RATE_LIMITED_COOLDOWN,
    AccessChallengeBlockedError,
    RateLimitedCooldownError,
)
from src.modules.security.exceptions import (
    ERR_CIRCULAR_REDIRECT,
    ERR_MAX_REDIRECTS_EXCEEDED,
    CircularRedirectError,
    MaxRedirectsExceededError,
    SecurityValidationError,
)
from src.modules.security.models import ValidatedUrl
from src.modules.security.services.link_validator_service import LinkValidatorService

logger = logging.getLogger(__name__)

# [OMA-W005-T012] Bounded multi-renderer Chromium launch flags (<=1 GB RAM server limit)
DEFAULT_CHROMIUM_ARGS = [
    "--disable-dev-shm-usage",
    "--no-zygote",
    "--disable-gpu",
    "--no-sandbox",
    "--renderer-process-limit=2",
    "--js-flags=--max-old-space-size=128",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-default-apps",
    "--disable-sync",
    "--no-first-run",
]

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36 AfaqBot/1.0"
)

MAX_HTTP_REDIRECT_HOPS = 5
MAX_HTTP_HTML_BYTES = 10 * 1024 * 1024
REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)
_NON_HTML_CONTENT_PREFIXES = (
    "application/pdf",
    "application/octet-stream",
    "application/zip",
    "image/",
    "video/",
    "audio/",
)
_JS_NOSCRIPT_PHRASES = (
    "enable javascript",
    "javascript is required",
    "requires javascript",
    "turn on javascript",
    "without javascript",
)
_SPA_MOUNT_MARKERS = (
    'id="root"',
    "id='root'",
    'id="app"',
    "id='app'",
    'id="__next"',
    "id='__next'",
    'id="__nuxt"',
    "id='__nuxt'",
    "<app-root",
)

# [OMA-W005-T012] Known advertising and tracking network domains to block in route handler
TRACKING_DOMAINS = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "facebook.net",
    "connect.facebook.net",
    "adservice.google",
    "adnxs.com",
    "criteo.com",
    "hotjar.com",
    "scorecardresearch.com",
    "clarity.ms",
)

# [OMA-W005-T012] Tokens indicating Cloudflare Turnstile, CAPTCHA, or anti-bot challenge DOMs
BOT_CHALLENGE_INDICATORS = (
    "cf-turnstile",
    "challenges.cloudflare.com",
    "cf-challenge",
    "g-recaptcha",
    "hcaptcha",
    "cf_chl_prog",
    'id="challenge-running"',
    "cf-browser-verification",
    "<title>Just a Moment...</title>",
    "<title>Security Check</title>",
    "Checking your browser before accessing",
)

# [OMA-W005-T013] Client-side JavaScript snippet to unhide tabbed containers
JS_UNHIDE_TABS_SCRIPT = """
() => {
    const selectors = [
        '.tab-pane',
        '[role="tabpanel"]',
        '.tab-content > div',
        '.accordion-collapse',
        '[aria-hidden="true"]',
        '[hidden]'
    ];
    for (const sel of selectors) {
        document.querySelectorAll(sel).forEach(el => {
            el.classList.add('active', 'show', 'in');
            el.classList.remove('fade', 'collapse', 'hidden');
            el.removeAttribute('hidden');
            if (el.getAttribute('aria-hidden') === 'true') {
                el.setAttribute('aria-hidden', 'false');
            }
            el.style.display = 'block';
            el.style.visibility = 'visible';
            el.style.opacity = '1';
            el.style.height = 'auto';
        });
    }
    // Reveal hidden contents in tab panes with inline style display: none
    document.querySelectorAll('.tab-content [style*="none"], [role="tablist"] ~ div [style*="none"]').forEach(el => {
        el.style.display = 'block';
    });
}
"""

# [OMA-W005-T013] Maximum sub-page traversal depth cap (tree depth <= 4, total pages <= 5)
MAX_SUBPAGES_CAP = 5

_BLOCKED_INTERNAL_HOSTS = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "::1",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
    }
)
_LOOPBACK_FIXTURE_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_HOP_BY_HOP_PROXY_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
    }
)


def _check_ssrf_target(host: str, port: int | None) -> tuple[bool, bool, bool]:
    """Validates host/IP, port allowlist (80/443), and tracker blocklist.

    Returns (is_allowed, is_ip_literal, loopback_allowed).
    Non-standard ports on loopback are allowed ONLY when
    LinkValidatorService.is_ip_blocked(host) returns False (test fixtures).
    """
    cleaned_host = (host or "").rstrip(".")
    lower_host = cleaned_host.lower()
    if not cleaned_host:
        return False, False, False

    is_ip_literal = False
    try:
        ipaddress.ip_address(cleaned_host)
        is_ip_literal = True
    except ValueError:
        pass

    loopback_allowed = (
        lower_host in _LOOPBACK_FIXTURE_HOSTS
        and not LinkValidatorService.is_ip_blocked(cleaned_host)
    )

    if port not in (None, 80, 443) and not loopback_allowed:
        return False, is_ip_literal, False

    if not loopback_allowed:
        if is_ip_literal:
            if LinkValidatorService.is_ip_blocked(cleaned_host):
                return False, True, False
        elif (
            lower_host in _BLOCKED_INTERNAL_HOSTS
            or lower_host.endswith(".localhost")
            or lower_host.endswith(".local")
            or lower_host.endswith(".internal")
        ):
            return False, False, False

    if any(tracker in lower_host for tracker in TRACKING_DOMAINS):
        return False, is_ip_literal, loopback_allowed

    return True, is_ip_literal, loopback_allowed


class _SSRFForwardProxy:
    """Internal loopback HTTP/CONNECT proxy enforcing single-DNS IP pinning and SSRF blocking."""

    def __init__(self) -> None:
        self._server: asyncio.AbstractServer | None = None
        self._port: int | None = None
        self._pinned_ips: dict[tuple[str, int], str] = {}
        self._active_tasks: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int | None:
        """Listening loopback TCP port if the proxy server is active."""
        return self._port

    def pin_host(self, host: str, port: int, resolved_ip: str) -> None:
        """Caches validated resolved IP for exact (host, port) to avoid duplicate DNS lookups."""
        cleaned = (host or "").rstrip(".").lower()
        if not cleaned or not resolved_ip:
            return
        if len(self._pinned_ips) >= 1024:
            self._pinned_ips.clear()
        self._pinned_ips[(cleaned, int(port))] = resolved_ip

    async def start(self) -> int:
        """Starts the loopback proxy server on an ephemeral port."""
        if self._server is not None and self._port is not None:
            return self._port
        self._server = await asyncio.start_server(self._dispatch_client, "127.0.0.1", 0)
        sockname = self._server.sockets[0].getsockname()
        self._port = int(sockname[1])
        return self._port

    async def close(self) -> None:
        """Stops the proxy server and cancels any active tunnel tasks."""
        if self._server is not None:
            self._server.close()
            for task in list(self._active_tasks):
                task.cancel()
            if self._active_tasks:
                await asyncio.gather(*self._active_tasks, return_exceptions=True)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            self._server = None
            self._port = None

    def _dispatch_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.create_task(self._handle_client(client_reader, client_writer))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    @staticmethod
    def _parse_connect_target(target: str) -> tuple[str, int] | None:
        if target.startswith("["):
            host_part, sep, port_str = target[1:].partition("]:")
            if not sep:
                return None
        else:
            host_part, sep, port_str = target.rpartition(":")
            if not sep:
                return None
        try:
            port = int(port_str)
        except ValueError:
            return None
        if not 1 <= port <= 65535:
            return None
        cleaned_host = host_part.rstrip(".")
        if not cleaned_host:
            return None
        return cleaned_host, port

    @staticmethod
    async def _send_error(writer: asyncio.StreamWriter, status_line: bytes) -> None:
        with contextlib.suppress(OSError, RuntimeError):
            writer.write(status_line)
            await writer.drain()

    @staticmethod
    async def _close_writer(writer: asyncio.StreamWriter) -> None:
        if not writer.is_closing():
            writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), timeout=1.0)

    @staticmethod
    async def _pipe_stream(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        send_eof: bool = True,
    ) -> None:
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            if send_eof and not writer.is_closing() and writer.can_write_eof():
                with contextlib.suppress(OSError, RuntimeError):
                    writer.write_eof()

    async def _resolve_target_ip(self, host: str, port: int) -> str | None:
        allowed, _, loopback_allowed = _check_ssrf_target(host, port)
        if not allowed:
            return None

        lower_host = host.rstrip(".").lower()
        cached_ip = self._pinned_ips.get((lower_host, port))
        if cached_ip and not LinkValidatorService.is_ip_blocked(cached_ip):
            return cached_ip

        if loopback_allowed:
            return "::1" if lower_host == "::1" else "127.0.0.1"

        try:
            resolved_ip = await LinkValidatorService.resolve_public_ip(host, port)
        except Exception:
            return None

        if LinkValidatorService.is_ip_blocked(resolved_ip):
            return None
        return resolved_ip

    async def _read_headers(
        self, reader: asyncio.StreamReader
    ) -> list[tuple[str, str]] | None:
        headers: list[tuple[str, str]] = []
        for _ in range(100):
            line = await asyncio.wait_for(reader.readline(), timeout=15.0)
            if not line:
                return None
            stripped = line.rstrip(b"\r\n")
            if not stripped:
                return headers
            decoded = stripped.decode("latin-1")
            name, sep, value = decoded.partition(":")
            if sep:
                headers.append((name.strip(), value.strip()))
        return None

    async def _handle_connect(
        self,
        target: str,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        parsed_target = self._parse_connect_target(target)
        if parsed_target is None:
            await self._send_error(
                client_writer, b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n"
            )
            return

        host, port = parsed_target
        resolved_ip = await self._resolve_target_ip(host, port)
        if not resolved_ip:
            await self._send_error(
                client_writer, b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n"
            )
            return

        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(resolved_ip, port), timeout=10.0
            )
        except (OSError, TimeoutError):
            await self._send_error(
                client_writer, b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n"
            )
            return

        try:
            client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await client_writer.drain()

            c2u = asyncio.create_task(self._pipe_stream(client_reader, upstream_writer))
            u2c = asyncio.create_task(self._pipe_stream(upstream_reader, client_writer))
            done, pending = await asyncio.wait(
                {c2u, u2c}, return_when=asyncio.FIRST_COMPLETED
            )
            if pending:
                await asyncio.wait(pending, timeout=5.0)
                for task in pending:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                with contextlib.suppress(BaseException):
                    task.result()
        finally:
            await self._close_writer(upstream_writer)

    async def _handle_http_request(
        self,
        method: str,
        target: str,
        version: str,
        headers: list[tuple[str, str]],
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        parsed = urllib.parse.urlsplit(target)
        if (parsed.scheme or "").lower() != "http" or not parsed.hostname:
            await self._send_error(
                client_writer, b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n"
            )
            return

        try:
            port = parsed.port or 80
        except ValueError:
            await self._send_error(
                client_writer, b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n"
            )
            return

        host = parsed.hostname.rstrip(".")
        resolved_ip = await self._resolve_target_ip(host, port)
        if not resolved_ip:
            await self._send_error(
                client_writer, b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n"
            )
            return

        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(resolved_ip, port), timeout=10.0
            )
        except (OSError, TimeoutError):
            await self._send_error(
                client_writer, b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n"
            )
            return

        try:
            origin_path = parsed.path or "/"
            if parsed.query:
                origin_path = f"{origin_path}?{parsed.query}"

            out_lines = [f"{method} {origin_path} {version}\r\n".encode("latin-1")]
            has_host_header = False
            for name, value in headers:
                lower_name = name.lower()
                if lower_name in _HOP_BY_HOP_PROXY_HEADERS:
                    continue
                if lower_name == "host":
                    has_host_header = True
                out_lines.append(f"{name}: {value}\r\n".encode("latin-1"))
            if not has_host_header:
                host_hdr = host if port == 80 else f"{host}:{port}"
                out_lines.append(f"Host: {host_hdr}\r\n".encode("latin-1"))
            out_lines.append(b"Connection: close\r\n\r\n")

            upstream_writer.write(b"".join(out_lines))
            await upstream_writer.drain()

            c2u = asyncio.create_task(self._pipe_stream(client_reader, upstream_writer))
            u2c = asyncio.create_task(
                self._pipe_stream(upstream_reader, client_writer, send_eof=False)
            )
            try:
                await u2c
            finally:
                if not c2u.done():
                    c2u.cancel()
                await asyncio.gather(c2u, return_exceptions=True)
        finally:
            await self._close_writer(upstream_writer)

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_line = await asyncio.wait_for(client_reader.readline(), timeout=15.0)
            if not raw_line:
                return
            request_line = raw_line.decode("latin-1").rstrip("\r\n")
            parts = request_line.split(" ", 2)
            if len(parts) != 3:
                await self._send_error(
                    client_writer,
                    b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n",
                )
                return

            method, target, version = parts
            headers = await self._read_headers(client_reader)
            if headers is None:
                await self._send_error(
                    client_writer,
                    b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n",
                )
                return

            if method.upper() == "CONNECT":
                await self._handle_connect(target, client_reader, client_writer)
            else:
                await self._handle_http_request(
                    method, target, version, headers, client_reader, client_writer
                )
        except (TimeoutError, ValueError, OSError, asyncio.CancelledError):
            pass
        finally:
            await self._close_writer(client_writer)


# [OMA-W005-T012] Data container capturing raw crawler output
@dataclass
class CrawlResult:
    """Raw output from crawler execution."""

    url: str
    canonical_url: str
    status_code: int
    html: str
    resolved_ip: str | None = None
    subpage_count: int = 1
    lineage_records: list[dict[str, Any]] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    has_unhidden_tabs: bool = False


# [OMA-W005-T012] [OMA-W005-T013] CrawlerService driver and lifecycle manager
class CrawlerService:
    """HTTP-first and pooled headless Chromium crawler with DOM extraction.

    Enforces:
      - Bounded concurrency via asyncio.Semaphore and per-domain politeness rate limiting
      - HTTP-first (httpx) path with IP pinning, SNI hostname, and per-hop SSRF redirect validation
      - Shared reusable Playwright Browser pool with bounded renderer processes and page recycling
      - Request interception (Anti-SSRF sub-request blocking & ad/asset pruning)
      - Client-side multi-tab DOM unhiding (.tab-pane, [role="tabpanel"])
      - Multi-page article virtual DOM concatenation with hard cap of 5 pages (depth <= 4)
    """

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._concurrency_semaphore = asyncio.Semaphore(
            max(1, int(self._settings.crawler_max_concurrent_crawls))
        )
        self._browser_semaphore = asyncio.Semaphore(
            max(1, int(self._settings.crawler_max_concurrent_browser_pages))
        )
        self._domain_locks: dict[str, asyncio.Lock] = {}
        self._domain_last_request: dict[str, float] = {}
        self._browser_lock = asyncio.Lock()
        self._playwright_cm: Any = None
        self._playwright: Any = None
        self._browser: Browser | None = None
        self._browser_pages_served: int = 0
        self._active_browser_users: int = 0
        self._retired_browsers: dict[int, tuple[Browser, int]] = {}
        self._proxy: _SSRFForwardProxy | None = None
        self._http_client_lock = asyncio.Lock()
        self._http_client: httpx.AsyncClient | None = None

    @property
    def max_concurrent_crawls(self) -> int:
        """Maximum concurrent crawls enforced by the crawler semaphore."""
        return max(1, int(self._settings.crawler_max_concurrent_crawls))

    # [OMA-W005-T012] Detect local system Chromium executable if Playwright bundled browser is missing
    @classmethod
    def _find_system_executable(cls) -> str | None:
        """Finds system-installed chromium binary path as fallback."""
        return shutil.which("chromium") or shutil.which("google-chrome")

    # [OMA-W005-T012] Build Chromium launch arguments including DNS pinning rules
    @classmethod
    def build_launch_args(
        cls,
        pinned_host: str | None = None,
        pinned_ip: str | None = None,
        extra_args: list[str] | None = None,
        renderer_process_limit: int | None = None,
    ) -> list[str]:
        """Constructs Chromium command line arguments with memory pruning and DNS pinning."""
        args = list(DEFAULT_CHROMIUM_ARGS)
        if renderer_process_limit is not None:
            limit_flag = (
                f"--renderer-process-limit={max(1, int(renderer_process_limit))}"
            )
            args = [
                limit_flag if arg.startswith("--renderer-process-limit=") else arg
                for arg in args
            ]
        if pinned_host and pinned_ip:
            args.append(f"--host-resolver-rules=MAP {pinned_host} {pinned_ip}")
        if extra_args:
            for a in extra_args:
                if a not in args:
                    args.append(a)
        return args

    @classmethod
    def _parse_soup(cls, html: str) -> BeautifulSoup:
        """Parses HTML using lxml when available, falling back to html.parser."""
        try:
            return BeautifulSoup(html, "lxml")
        except FeatureNotFound:
            return BeautifulSoup(html, "html.parser")

    @classmethod
    def _is_js_rendered_shell(cls, html: str) -> bool:
        """Detects empty or JS-rendered SPA shells that require headless Chromium fallback."""
        if not html or not html.strip():
            return True

        lower_html = html.lower()
        soup = cls._parse_soup(html)
        body = soup.body or soup
        for tag in body.find_all(["script", "style", "noscript", "template"]):
            tag.decompose()
        visible_text = body.get_text(" ", strip=True)
        text_len = len(visible_text)

        if text_len == 0:
            return True

        has_noscript_warning = "<noscript" in lower_html and any(
            phrase in lower_html for phrase in _JS_NOSCRIPT_PHRASES
        )
        if has_noscript_warning and text_len < 300:
            return True

        has_spa_mount = any(marker in lower_html for marker in _SPA_MOUNT_MARKERS)
        if has_spa_mount and text_len < 200:
            return True

        if "<script" in lower_html and text_len < 120:
            return True

        if 'http-equiv="refresh"' in lower_html and text_len < 150:
            return True

        return False

    async def _enforce_domain_rate_limit(
        self, host: str, delay_sec: float | None = None
    ) -> None:
        """Enforces per-domain politeness delay without blocking unrelated domains."""
        domain = (host or "").strip().lower()
        if not domain:
            return

        effective_delay = float(
            self._settings.crawler_default_rate_limit_delay_sec
            if delay_sec is None
            else delay_sec
        )
        if effective_delay <= 0:
            return

        domain_lock = self._domain_locks.setdefault(domain, asyncio.Lock())
        async with domain_lock:
            last_ts = self._domain_last_request.get(domain)
            if last_ts is not None:
                elapsed = time.monotonic() - last_ts
                if elapsed < effective_delay:
                    await asyncio.sleep(effective_delay - elapsed)
            self._domain_last_request[domain] = time.monotonic()

    async def _discard_http_cookies(self, response: httpx.Response) -> None:
        """Clears cookies on the shared HTTP client after every response to avoid cross-domain leaks."""
        if self._http_client is not None:
            self._http_client.cookies.clear()

    async def _get_http_client(self) -> httpx.AsyncClient:
        """Returns a shared httpx.AsyncClient with redirect following disabled."""
        async with self._http_client_lock:
            if self._http_client is None or self._http_client.is_closed:
                max_concurrent = max(
                    1, int(self._settings.crawler_max_concurrent_crawls)
                )
                self._http_client = httpx.AsyncClient(
                    follow_redirects=False,
                    timeout=httpx.Timeout(
                        timeout=float(self._settings.crawler_page_timeout_sec),
                        connect=10.0,
                    ),
                    limits=httpx.Limits(
                        max_connections=max(4, max_concurrent * 2),
                        max_keepalive_connections=max(2, max_concurrent),
                    ),
                    event_hooks={"response": [self._discard_http_cookies]},
                )
            return self._http_client

    async def _acquire_browser(self) -> Browser:
        """Acquires the shared Playwright Browser, launching or recycling it as needed."""
        recycle_limit = max(1, int(self._settings.crawler_browser_recycle_pages))
        async with self._browser_lock:
            if self._browser is not None:
                is_connected = True
                if callable(getattr(self._browser, "is_connected", None)):
                    is_connected = bool(self._browser.is_connected())
                needs_recycle = (
                    not is_connected or self._browser_pages_served >= recycle_limit
                )
                if needs_recycle:
                    old_browser = self._browser
                    active_users = self._active_browser_users
                    self._browser = None
                    self._browser_pages_served = 0
                    self._active_browser_users = 0
                    if not is_connected or active_users <= 0:
                        try:
                            await old_browser.close()
                        except Exception:
                            pass
                        gc.collect()
                    else:
                        self._retired_browsers[id(old_browser)] = (
                            old_browser,
                            active_users,
                        )

            if self._browser is None:
                if self._playwright is None:
                    self._playwright_cm = async_playwright()
                    self._playwright = await self._playwright_cm.__aenter__()

                launch_args = self.build_launch_args(
                    renderer_process_limit=self._settings.crawler_renderer_process_limit,
                )
                exec_path = self._find_system_executable()
                launched_browser = await self._playwright.chromium.launch(
                    headless=True,
                    executable_path=exec_path,
                    args=launch_args,
                )
                is_real_browser = getattr(
                    type(launched_browser), "__module__", ""
                ).startswith("playwright.")
                if is_real_browser:
                    try:
                        if self._proxy is None:
                            self._proxy = _SSRFForwardProxy()
                        await self._proxy.start()
                    except BaseException:
                        try:
                            await launched_browser.close()
                        except Exception:
                            pass
                        raise
                self._browser = launched_browser
                self._browser_pages_served = 0
                self._active_browser_users = 0

            self._browser_pages_served += 1
            self._active_browser_users += 1
            return self._browser

    async def _release_browser(
        self, browser: Browser, *, crashed: bool = False
    ) -> None:
        """Decrements active browser usage and recycles/closes retired or crashed instances."""
        recycle_limit = max(1, int(self._settings.crawler_browser_recycle_pages))
        async with self._browser_lock:
            if browser is self._browser:
                self._active_browser_users = max(0, self._active_browser_users - 1)
                is_connected = True
                if callable(getattr(browser, "is_connected", None)):
                    is_connected = bool(browser.is_connected())
                should_close = (
                    crashed
                    or not is_connected
                    or (
                        self._browser_pages_served >= recycle_limit
                        and self._active_browser_users == 0
                    )
                )
                if should_close:
                    self._browser = None
                    self._browser_pages_served = 0
                    self._active_browser_users = 0
                    try:
                        await browser.close()
                    except Exception:
                        pass
                    gc.collect()
            else:
                browser_key = id(browser)
                if browser_key in self._retired_browsers:
                    retired_browser, remaining = self._retired_browsers[browser_key]
                    remaining -= 1
                    if remaining <= 0 or crashed:
                        del self._retired_browsers[browser_key]
                        try:
                            await retired_browser.close()
                        except Exception:
                            pass
                        gc.collect()
                    else:
                        self._retired_browsers[browser_key] = (
                            retired_browser,
                            remaining,
                        )

    async def close(self) -> None:
        """Cleanly shuts down shared browser instances, Playwright driver, and httpx client."""
        async with self._browser_lock:
            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            self._browser_pages_served = 0
            self._active_browser_users = 0

            for retired_browser, _ in list(self._retired_browsers.values()):
                try:
                    await retired_browser.close()
                except Exception:
                    pass
            self._retired_browsers.clear()

            if self._playwright_cm is not None:
                try:
                    await self._playwright_cm.__aexit__(None, None, None)
                except Exception:
                    pass
                self._playwright_cm = None
                self._playwright = None

            if self._proxy is not None:
                try:
                    await self._proxy.close()
                except Exception:
                    pass
                self._proxy = None

        async with self._http_client_lock:
            if self._http_client is not None:
                try:
                    await self._http_client.aclose()
                except Exception:
                    pass
                self._http_client = None

    # [OMA-W005-T012] Detect Cloudflare Turnstile, CAPTCHA, or bot challenge in DOM
    @classmethod
    def detect_access_challenge(cls, html: str) -> bool:
        """Returns True if the HTML payload contains access challenge or bot protection tokens."""
        if not html:
            return False
        lower_html = html.lower()
        return any(
            indicator.lower() in lower_html for indicator in BOT_CHALLENGE_INDICATORS
        )

    # [OMA-W005-T012] Evaluate HTTP status codes for rate-limiting cooldown
    @classmethod
    def check_rate_limit(cls, status_code: int, headers: dict[str, str]) -> None:
        """Inspects response for HTTP 429/503 and triggers RateLimitedCooldownError if delay > 300s."""
        if status_code in (429, 503):
            retry_hdr = headers.get("retry-after") or headers.get("Retry-After")
            retry_seconds = None
            if retry_hdr:
                try:
                    retry_seconds = float(retry_hdr.strip())
                except ValueError:
                    pass

            if retry_seconds is not None and retry_seconds > 300:
                logger.warning(
                    "Rate limit exceeded (HTTP %d) with Retry-After %ss > 300s",
                    status_code,
                    retry_seconds,
                )
                raise RateLimitedCooldownError(
                    f"Target host rate-limited requests (Retry-After: {retry_seconds}s)",
                    code=ERR_RATE_LIMITED_COOLDOWN,
                    cool_down_seconds=retry_seconds,
                    details={
                        "status_code": status_code,
                        "retry_after": retry_seconds,
                    },
                )

    # [OMA-W005-T012] Route handler for sub-request interception (Anti-SSRF & ad blocking)
    @classmethod
    async def _handle_route_interception(
        cls,
        route: Route,
        block_media: bool = True,
        block_heavy_assets: bool = False,
        pinned_ips: dict[tuple[str, int], str] | None = None,
    ) -> None:
        """Intercepts outgoing sub-requests to block private IPs, trackers, and heavy assets."""
        req = route.request
        req_url = req.url
        parsed = urllib.parse.urlsplit(req_url)
        scheme = (parsed.scheme or "").lower()

        if scheme in ("data", "blob", "about"):
            await route.continue_()
            return

        if scheme not in ("http", "https"):
            logger.debug("Aborted unsupported scheme sub-request: %s", scheme)
            await route.abort("blockedbyclient")
            return

        host = (parsed.hostname or "").rstrip(".")
        if not host:
            logger.debug("Aborted sub-request missing hostname: %s", req_url)
            await route.abort("blockedbyclient")
            return

        try:
            req_port = parsed.port
        except ValueError:
            logger.debug("Aborted sub-request with invalid port: %s", req_url)
            await route.abort("blockedbyclient")
            return

        allowed, is_ip_literal, loopback_allowed = _check_ssrf_target(host, req_port)
        if not allowed:
            logger.debug("Aborted SSRF/blocked sub-request: %s", req_url)
            await route.abort("blockedbyclient")
            return

        # Block heavy assets/media resources to conserve bandwidth and memory
        if block_heavy_assets and req.resource_type in (
            "image",
            "media",
            "font",
            "stylesheet",
            "websocket",
        ):
            await route.abort("blockedbyclient")
            return

        if block_media and req.resource_type in ("image", "media", "font"):
            await route.abort("blockedbyclient")
            return

        # Resolve non-literal hostnames asynchronously and reject non-public destinations
        if not is_ip_literal and not loopback_allowed:
            port = req_port or (443 if scheme == "https" else 80)
            if not (pinned_ips and (host.lower(), port) in pinned_ips):
                try:
                    await LinkValidatorService.resolve_public_ip(host, port)
                except Exception as exc:
                    logger.debug(
                        "Aborted SSRF/unresolvable sub-request to %s: %s", host, exc
                    )
                    await route.abort("blockedbyclient")
                    return

        await route.continue_()

    # [OMA-W005-T013] Execute client-side JavaScript to unhide hidden tabbed containers in Playwright
    @classmethod
    async def unhide_tabs_in_page(cls, page: Page) -> None:
        """Executes client-side script in Playwright page to make all tab panels visible."""
        try:
            await page.evaluate(JS_UNHIDE_TABS_SCRIPT)
            logger.debug("Client-side multi-tab unhiding script executed successfully")
        except Exception as e:
            logger.warning("Failed to evaluate multi-tab unhiding script: %s", e)

    @classmethod
    async def navigate_to_catalog_entry(
        cls, page: Page, navigation: dict | None, base_url: str
    ) -> str:
        """Navigate to the discovered catalog entry (URL or tab) safely.

        Returns the resulting page HTML. Only CSS selectors validated by the caller
        are activated; no JavaScript or LLM-provided instructions are executed.
        """
        navigation = navigation or {}
        nav_type = navigation.get("type")
        if nav_type == "url":
            href = navigation.get("href")
            if href:
                target = urllib.parse.urljoin(base_url, str(href).strip())
                from src.modules.security.services.link_validator_service import (
                    LinkValidatorService,
                )

                validated = await LinkValidatorService.validate_url(
                    target, allow_redirects=True
                )
                await page.goto(validated.canonical_url, wait_until="domcontentloaded")
                await cls._wait_for_spa_hydration(page, timeout_ms=10000)
                return await page.content()
        selector = navigation.get("selector")
        if nav_type == "tab" and selector:
            # Validate selector format: must be a CSS selector, not code
            if (
                not isinstance(selector, str)
                or ";" in selector
                or "javascript:" in selector.lower()
            ):
                logger.warning("Invalid catalog selector: %s", selector)
                return await page.content()
            try:
                await page.click(selector, timeout=5000)
                await page.wait_for_load_state("domcontentloaded")
                await cls._wait_for_spa_hydration(page, timeout_ms=8000)
            except Exception as exc:
                logger.warning(
                    "Catalog tab activation failed for %s: %s", selector, exc
                )
        return await page.content()

    @staticmethod
    async def _wait_for_spa_hydration(page: Page, *, timeout_ms: int = 10000) -> None:
        """Wait for SPA frameworks (React/Vue/Next) to hydrate and fetch initial data."""
        idle_timeout = min(max(timeout_ms, 2000), 8000)
        try:
            await page.wait_for_load_state("networkidle", timeout=idle_timeout)
        except Exception:
            logger.debug(
                "networkidle wait timed out after %dms; continuing", idle_timeout
            )
        try:
            await page.wait_for_function(
                "() => document.body && document.body.innerText.trim().length >= 80",
                timeout=4000,
            )
        except Exception:
            logger.debug(
                "SPA body hydration wait timed out; continuing with current DOM"
            )

    # [OMA-W005-T013] DOM-level static unhiding helper using BeautifulSoup
    @classmethod
    def unhide_tabs_in_html(cls, html: str) -> str:
        """Modifies HTML markup to force hidden tab containers into active, visible state.

        Targets .tab-pane, [role="tabpanel"], .accordion-collapse, [aria-hidden="true"],
        and inline display: none / visibility: hidden.
        """
        if not html:
            return ""

        soup = cls._parse_soup(html)
        selector_query = (
            ".tab-pane, [role='tabpanel'], .tab-content > div, "
            ".accordion-collapse, [aria-hidden='true'], [hidden]"
        )

        matched_elements = soup.select(selector_query)
        for el in matched_elements:
            raw_classes = el.get("class")
            if isinstance(raw_classes, str):
                classes: list[str] = raw_classes.split()
            elif isinstance(raw_classes, list):
                classes = [str(c) for c in raw_classes]
            else:
                classes = []

            # Add active and show classes
            for add_cls in ("active", "show", "in"):
                if add_cls not in classes:
                    classes.append(add_cls)

            # Remove collapse, fade, hidden classes
            classes = [c for c in classes if c not in ("collapse", "fade", "hidden")]
            el["class"] = classes  # type: ignore[assignment]

            if el.has_attr("hidden"):
                del el["hidden"]

            if el.get("aria-hidden") == "true":
                el["aria-hidden"] = "false"

            # Clean inline style
            raw_style = el.get("style")
            style = raw_style if isinstance(raw_style, str) else ""
            if style:
                style = re.sub(
                    r"display\s*:\s*none\s*;?", "display: block;", style, flags=re.I
                )
                style = re.sub(
                    r"visibility\s*:\s*hidden\s*;?",
                    "visibility: visible;",
                    style,
                    flags=re.I,
                )
                el["style"] = style

        return str(soup)

    # [OMA-W005-T013] Extract next sub-page pagination URL from article HTML
    @classmethod
    def extract_subpage_link(
        cls,
        html: str,
        current_url: str,
        subpage_selector: str | None = None,
    ) -> str | None:
        """Extracts the next sub-page link from article HTML."""
        if not html:
            return None

        soup = cls._parse_soup(html)

        # 1. Try explicit user selector if supplied
        if subpage_selector:
            candidate = soup.select_one(subpage_selector)
            if candidate:
                href = candidate.get("href")
                if href and isinstance(href, str) and href.strip() and href != "#":
                    return urllib.parse.urljoin(current_url, href.strip())

        # 2. Try standard sub-page selectors
        common_selectors = [
            "a.next",
            ".nav-links a.next",
            ".pagination .next a",
            ".page-links a.next",
            "a[rel='next']",
            ".page-nav a.next",
        ]
        for sel in common_selectors:
            candidate = soup.select_one(sel)
            if candidate:
                href = candidate.get("href")
                if href and isinstance(href, str) and href.strip() and href != "#":
                    next_url = urllib.parse.urljoin(current_url, href.strip())
                    if next_url != current_url:
                        return next_url

        # 3. Look for links containing "Next Page" or "التالي"
        for a_tag in soup.find_all("a", href=True):
            text = a_tag.get_text(strip=True).lower()
            if text in ("next", "next page", "التالي", "الصفحة التالية", "»"):
                href = str(a_tag["href"]).strip()
                if href and href != "#":
                    next_url = urllib.parse.urljoin(current_url, href)
                    if next_url != current_url:
                        return next_url

        return None

    # [OMA-W005-T013] Concatenate multi-page article bodies into a unified virtual HTML document
    @classmethod
    def concatenate_virtual_dom(cls, pages_html: list[str]) -> str:
        """Concatenates sequential sub-page article bodies into a single virtual HTML document."""
        if not pages_html:
            return ""
        if len(pages_html) == 1:
            return pages_html[0]

        root_soup = cls._parse_soup(pages_html[0])

        # Identify main content container in root document
        root_container = (
            root_soup.find("article")
            or root_soup.find("main")
            or root_soup.find(
                class_=re.compile(
                    r"(entry-content|post-content|article-body|grant-detail)"
                )
            )
            or root_soup.find(id=re.compile(r"(content|main|article)"))
            or root_soup.body
            or root_soup
        )

        for idx, sub_html in enumerate(pages_html[1:], start=2):
            sub_soup = cls._parse_soup(sub_html)
            sub_container = (
                sub_soup.find("article")
                or sub_soup.find("main")
                or sub_soup.find(
                    class_=re.compile(
                        r"(entry-content|post-content|article-body|grant-detail)"
                    )
                )
                or sub_soup.find(id=re.compile(r"(content|main|article)"))
                or sub_soup.body
                or sub_soup
            )

            # Create virtual sub-page wrapper
            wrapper = root_soup.new_tag(
                "div",
                attrs={
                    "class": "afaq-subpage-section",
                    "data-page": str(idx),
                    "data-tree-depth": str(idx - 1),
                },
            )

            # Transfer content
            if isinstance(sub_container, Tag):
                for child in list(sub_container.children):
                    wrapper.append(child)
            else:
                wrapper.append(sub_soup)

            if isinstance(root_container, Tag):
                root_container.append(wrapper)
            else:
                root_soup.append(wrapper)

        return str(root_soup)

    async def _fetch_via_http(
        self,
        original_url: str,
        validated: ValidatedUrl,
        timeout_sec: float,
        rate_limit_delay_sec: float | None,
        root_listing_id: str | None,
    ) -> tuple[CrawlResult | None, ValidatedUrl, bool]:
        """Attempts fast IP-pinned HTTP-first fetch with per-hop SSRF redirect validation.

        Returns (CrawlResult | None, last_validated_url, had_http_error).
        Returns None when Playwright fallback is required (403/429/503, bot challenge,
        JS-rendered SPA shell, non-HTML payload, oversized body, or transport/TLS error).
        """
        client = await self._get_http_client()
        current_val = validated
        visited = {original_url, current_val.canonical_url}
        redirect_hops = 0

        try:
            while True:
                client.cookies.clear()
                await self._enforce_domain_rate_limit(
                    current_val.host, delay_sec=rate_limit_delay_sec
                )
                request_url, pinned_headers, extensions = (
                    LinkValidatorService.build_pinned_request_target(
                        canonical_url=current_val.canonical_url,
                        host=current_val.host,
                        resolved_ip=current_val.resolved_ip,
                        scheme=current_val.scheme,
                        port=current_val.port,
                    )
                )
                req_headers = {
                    "User-Agent": DEFAULT_USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    **pinned_headers,
                }

                next_hop_val: ValidatedUrl | None = None
                async with client.stream(
                    "GET",
                    request_url,
                    headers=req_headers,
                    extensions=extensions,
                    timeout=timeout_sec,
                    follow_redirects=False,
                ) as response:
                    client.cookies.clear()

                    if response.status_code in REDIRECT_STATUS_CODES:
                        redirect_hops += 1
                        if redirect_hops > MAX_HTTP_REDIRECT_HOPS:
                            raise MaxRedirectsExceededError(
                                f"Maximum redirect hops ({MAX_HTTP_REDIRECT_HOPS}) exceeded",
                                error_code=ERR_MAX_REDIRECTS_EXCEEDED,
                            )
                        location = response.headers.get("location")
                        if not location:
                            return None, current_val, False

                        next_url = urllib.parse.urljoin(
                            current_val.canonical_url, location
                        ).strip()
                        if next_url in visited:
                            raise CircularRedirectError(
                                f"Circular redirect detected: {next_url}",
                                error_code=ERR_CIRCULAR_REDIRECT,
                            )

                        next_val = await LinkValidatorService.validate_url(
                            next_url, allow_redirects=False
                        )
                        if next_val.canonical_url in visited:
                            raise CircularRedirectError(
                                f"Circular redirect detected: {next_val.canonical_url}",
                                error_code=ERR_CIRCULAR_REDIRECT,
                            )
                        visited.add(next_url)
                        visited.add(next_val.canonical_url)
                        next_hop_val = next_val
                    else:
                        resp_headers = {k: v for k, v in response.headers.items()}
                        self.check_rate_limit(response.status_code, resp_headers)

                        if response.status_code in (403, 429, 503):
                            logger.debug(
                                "HTTP-first received status %d for %s; falling back to Playwright",
                                response.status_code,
                                current_val.canonical_url,
                            )
                            return None, current_val, False

                        content_type = response.headers.get("content-type", "").lower()
                        if any(
                            content_type.startswith(prefix)
                            for prefix in _NON_HTML_CONTENT_PREFIXES
                        ):
                            logger.debug(
                                "HTTP-first received non-HTML content-type %s for %s; falling back to Playwright",
                                content_type,
                                current_val.canonical_url,
                            )
                            return None, current_val, False

                        content_length_hdr = response.headers.get("content-length")
                        if content_length_hdr:
                            try:
                                if (
                                    int(content_length_hdr.strip())
                                    > MAX_HTTP_HTML_BYTES
                                ):
                                    logger.warning(
                                        "HTTP-first Content-Length %s exceeds %d bytes for %s; aborting stream",
                                        content_length_hdr,
                                        MAX_HTTP_HTML_BYTES,
                                        current_val.canonical_url,
                                    )
                                    return None, current_val, False
                            except ValueError:
                                pass

                        chunks: list[bytes] = []
                        total_bytes = 0
                        async for chunk in response.aiter_bytes():
                            total_bytes += len(chunk)
                            if total_bytes > MAX_HTTP_HTML_BYTES:
                                logger.warning(
                                    "HTTP-first streamed body exceeded %d bytes for %s; aborting stream",
                                    MAX_HTTP_HTML_BYTES,
                                    current_val.canonical_url,
                                )
                                return None, current_val, False
                            chunks.append(chunk)

                        raw_bytes = b"".join(chunks)
                        encoding = response.encoding or "utf-8"
                        try:
                            html_content = raw_bytes.decode(encoding, errors="replace")
                        except LookupError:
                            html_content = raw_bytes.decode("utf-8", errors="replace")

                        if self.detect_access_challenge(html_content):
                            logger.debug(
                                "HTTP-first detected access challenge for %s; falling back to Playwright",
                                current_val.canonical_url,
                            )
                            return None, current_val, False

                        if self._is_js_rendered_shell(html_content):
                            logger.debug(
                                "HTTP-first detected JS-rendered shell for %s; falling back to Playwright",
                                current_val.canonical_url,
                            )
                            return None, current_val, False

                        return (
                            CrawlResult(
                                url=original_url,
                                canonical_url=current_val.canonical_url,
                                status_code=response.status_code,
                                html=html_content,
                                resolved_ip=current_val.resolved_ip,
                                subpage_count=1,
                                lineage_records=[
                                    {
                                        "url": current_val.canonical_url,
                                        "tree_depth": 0,
                                        "parent_id": None,
                                        "root_listing_id": root_listing_id,
                                        "page_index": 1,
                                    }
                                ],
                                headers=resp_headers,
                                has_unhidden_tabs=False,
                            ),
                            current_val,
                            False,
                        )

                if next_hop_val is not None:
                    current_val = next_hop_val
                    continue
        except (SecurityValidationError, RateLimitedCooldownError):
            raise
        except httpx.HTTPError as exc:
            logger.debug(
                "HTTP-first request failed for %s (%s); falling back to Playwright",
                current_val.canonical_url,
                exc,
            )
            return None, current_val, True
        finally:
            client.cookies.clear()

    async def _crawl_via_playwright(
        self,
        *,
        original_url: str,
        validated: ValidatedUrl,
        unhide_tabs: bool,
        has_multi_page: bool,
        subpage_selector: str | None,
        max_subpages: int,
        wait_for_selector: str | None,
        timeout_ms: int,
        block_media: bool,
        block_heavy_assets: bool,
        root_listing_id: str | None,
        rate_limit_delay_sec: float | None,
    ) -> CrawlResult:
        """Executes crawl using the shared Playwright Browser pool with isolated contexts."""
        pinned_host = validated.host
        pinned_ip = validated.resolved_ip

        pages_html: list[str] = []
        lineage_records: list[dict[str, Any]] = []
        visited_subpages: set[str] = {validated.canonical_url, original_url}

        current_target_url = validated.canonical_url
        current_host = pinned_host
        current_depth = 0
        parent_id: str | None = None
        primary_status_code = 200
        primary_headers: dict[str, str] = {}

        async with self._browser_semaphore:
            browser = await self._acquire_browser()
            context: BrowserContext | None = None
            page: Page | None = None
            crashed = False

            try:
                if self._proxy is not None and validated.resolved_ip:
                    self._proxy.pin_host(
                        validated.host,
                        validated.port,
                        validated.resolved_ip,
                    )

                context_kwargs: dict[str, Any] = {
                    "user_agent": DEFAULT_USER_AGENT,
                    "ignore_https_errors": False,
                }
                if self._proxy is not None and self._proxy.port is not None:
                    context_kwargs["proxy"] = {
                        "server": f"http://127.0.0.1:{self._proxy.port}"
                    }

                context = await browser.new_context(**context_kwargs)
                route_result = context.route(
                    "**/*",
                    lambda route: self._handle_route_interception(
                        route=route,
                        block_media=block_media,
                        block_heavy_assets=block_heavy_assets,
                        pinned_ips=self._proxy._pinned_ips if self._proxy else None,
                    ),
                )
                if inspect.isawaitable(route_result):
                    await route_result

                page = await context.new_page()

                while current_depth < max_subpages:
                    await self._enforce_domain_rate_limit(
                        current_host, delay_sec=rate_limit_delay_sec
                    )
                    logger.info(
                        "Navigating to %s (tree depth: %d, max: %d)",
                        current_target_url,
                        current_depth,
                        max_subpages,
                    )

                    response: Response | None = await page.goto(
                        current_target_url,
                        wait_until="domcontentloaded",
                        timeout=timeout_ms,
                    )

                    status_code = response.status if response else 200
                    resp_headers = dict(response.headers) if response else {}

                    if current_depth == 0:
                        primary_status_code = status_code
                        primary_headers = resp_headers

                    self.check_rate_limit(status_code, resp_headers)

                    if wait_for_selector:
                        try:
                            await page.wait_for_selector(
                                wait_for_selector, timeout=5000
                            )
                        except Exception:
                            logger.debug(
                                "Selector %s not found within 5s", wait_for_selector
                            )
                    else:
                        await self._wait_for_spa_hydration(page, timeout_ms=timeout_ms)

                    if unhide_tabs:
                        await self.unhide_tabs_in_page(page)

                    html_content = await page.content()

                    if self.detect_access_challenge(html_content):
                        logger.warning(
                            "Access challenge detected on %s: raising AccessChallengeBlockedError",
                            current_target_url,
                        )
                        raise AccessChallengeBlockedError(
                            f"Crawl blocked by access challenge on {current_target_url}",
                            code=ERR_ACCESS_CHALLENGE_BLOCKED,
                            details={"url": current_target_url},
                        )

                    if unhide_tabs:
                        html_content = self.unhide_tabs_in_html(html_content)

                    pages_html.append(html_content)

                    lineage_records.append(
                        {
                            "url": current_target_url,
                            "tree_depth": current_depth,
                            "parent_id": parent_id,
                            "root_listing_id": root_listing_id,
                            "page_index": current_depth + 1,
                        }
                    )

                    if not has_multi_page:
                        break

                    next_subpage = self.extract_subpage_link(
                        html=html_content,
                        current_url=current_target_url,
                        subpage_selector=subpage_selector,
                    )

                    if not next_subpage or next_subpage in visited_subpages:
                        break

                    # Always validate every multi-page hop before navigation
                    next_subpage_raw = next_subpage.strip()
                    try:
                        subpage_val = await LinkValidatorService.validate_url(
                            next_subpage_raw
                        )
                        if subpage_val.original_url == next_subpage_raw:
                            next_subpage = subpage_val.canonical_url
                        else:
                            next_subpage = next_subpage_raw
                        subpage_host = subpage_val.host
                        if self._proxy is not None and subpage_val.resolved_ip:
                            self._proxy.pin_host(
                                subpage_val.host,
                                subpage_val.port,
                                subpage_val.resolved_ip,
                            )
                    except Exception as subpage_err:
                        logger.warning(
                            "Multi-page subpage %s failed security validation: %s. Halting multi-page traversal.",
                            next_subpage_raw,
                            subpage_err,
                        )
                        break

                    if next_subpage in visited_subpages:
                        break

                    if current_depth + 1 >= max_subpages:
                        logger.warning(
                            "Multi-page article reached maximum cap of %d pages. Halting recursion.",
                            max_subpages,
                        )
                        break

                    visited_subpages.add(next_subpage)
                    parent_id = current_target_url
                    current_target_url = next_subpage
                    current_host = subpage_host or current_host
                    current_depth += 1

                final_html = self.concatenate_virtual_dom(pages_html)

                return CrawlResult(
                    url=original_url,
                    canonical_url=validated.canonical_url,
                    status_code=primary_status_code,
                    html=final_html,
                    resolved_ip=pinned_ip,
                    subpage_count=len(pages_html),
                    lineage_records=lineage_records,
                    headers=primary_headers,
                    has_unhidden_tabs=unhide_tabs,
                )
            except BaseException as exc:
                if not isinstance(exc, asyncio.CancelledError) and (
                    callable(getattr(browser, "is_connected", None))
                    and not browser.is_connected()
                ):
                    crashed = True
                raise
            finally:
                cancelled_exc: asyncio.CancelledError | None = None
                if page is not None:
                    try:
                        await page.close()
                    except asyncio.CancelledError as exc:
                        cancelled_exc = exc
                    except BaseException:
                        pass
                if context is not None:
                    try:
                        await context.close()
                    except asyncio.CancelledError as exc:
                        cancelled_exc = exc
                    except BaseException:
                        pass
                try:
                    await asyncio.shield(
                        self._release_browser(browser, crashed=crashed)
                    )
                except asyncio.CancelledError as exc:
                    cancelled_exc = exc
                if cancelled_exc is not None:
                    raise cancelled_exc

    # [OMA-W005-T012] [OMA-W005-T013] Master crawl method with HTTP-first fast path & pooled Playwright fallback
    async def crawl_page(
        self,
        url: str,
        unhide_tabs: bool = False,
        has_multi_page: bool = False,
        subpage_selector: str | None = None,
        max_subpages: int = MAX_SUBPAGES_CAP,
        wait_for_selector: str | None = None,
        page_timeout_sec: int | None = None,
        block_media: bool = True,
        root_listing_id: str | None = None,
        block_heavy_assets: bool = False,
        rate_limit_delay_sec: float | None = None,
    ) -> CrawlResult:
        """Crawls URL via IP-pinned HTTP-first path with shared Playwright fallback.

        Performs:
          1. Pre-navigation URL inspection and Anti-SSRF validation via LinkValidatorService.
          2. Bounded concurrency via Semaphore and per-domain politeness rate limiting.
          3. Fast IP-pinned HTTP-first fetch (with per-hop SSRF redirect validation) when eligible.
          4. Graceful fallback to shared Playwright Browser pool on challenge, block, or JS shell.
          5. Sub-request interception, optional tab unhiding, and multi-page concatenation.
        """
        timeout_sec = float(page_timeout_sec or self._settings.crawler_page_timeout_sec)
        timeout_ms = int(timeout_sec * 1000)
        http_first_eligible = (
            bool(self._settings.crawler_http_first_enabled)
            and not unhide_tabs
            and not has_multi_page
            and not wait_for_selector
        )

        # Step 1: Always validate URL with LinkValidatorService before any network I/O
        validated = await LinkValidatorService.validate_url(
            url, allow_redirects=not http_first_eligible
        )

        async with self._concurrency_semaphore:
            if http_first_eligible:
                http_result, validated, had_http_error = await self._fetch_via_http(
                    original_url=url,
                    validated=validated,
                    timeout_sec=timeout_sec,
                    rate_limit_delay_sec=rate_limit_delay_sec,
                    root_listing_id=root_listing_id,
                )
                if http_result is not None:
                    return http_result
                if had_http_error:
                    validated = await LinkValidatorService.validate_url(
                        validated.canonical_url, allow_redirects=True
                    )

            return await self._crawl_via_playwright(
                original_url=url,
                validated=validated,
                unhide_tabs=unhide_tabs,
                has_multi_page=has_multi_page,
                subpage_selector=subpage_selector,
                max_subpages=max_subpages,
                wait_for_selector=wait_for_selector,
                timeout_ms=timeout_ms,
                block_media=block_media,
                block_heavy_assets=block_heavy_assets,
                root_listing_id=root_listing_id,
                rate_limit_delay_sec=rate_limit_delay_sec,
            )
