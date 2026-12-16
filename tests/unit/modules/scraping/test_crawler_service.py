# [OMA-W005-T009] [OMA-W005-T010] [OMA-W005-T014] Unit tests for CrawlerService

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.modules.core.config.settings import Settings
from src.modules.scraping.exceptions import (
    ERR_ACCESS_CHALLENGE_BLOCKED,
    ERR_RATE_LIMITED_COOLDOWN,
    AccessChallengeBlockedError,
    RateLimitedCooldownError,
)
from src.modules.scraping.services import crawler_service as crawler_service_module
from src.modules.scraping.services.crawler_service import (
    JS_UNHIDE_TABS_SCRIPT,
    CrawlerService,
    CrawlResult,
    _check_ssrf_target,
    _SSRFForwardProxy,
)
from src.modules.security.exceptions import SSRFAttemptBlockedError
from src.modules.security.models import ValidatedUrl
from src.modules.security.services.link_validator_service import LinkValidatorService


# [OMA-W005-T009] Test Chromium memory pruning flags strictly bound to <= 1 GB RAM server limit
def test_build_launch_args_memory_flags():
    """Protects ARCH-003 & UC-02: Verifies required memory pruning flags are passed to Chromium."""
    args = CrawlerService.build_launch_args()

    assert "--disable-dev-shm-usage" in args
    assert "--no-zygote" in args
    assert "--disable-gpu" in args
    assert "--no-sandbox" in args
    assert "--single-process" not in args
    assert "--renderer-process-limit=2" in args
    assert "--js-flags=--max-old-space-size=128" in args
    assert "--disable-extensions" in args
    assert "--disable-background-networking" in args


# [OMA-W005-T009] Test DNS pinning flag construction in Chromium launch args
def test_build_launch_args_dns_pinning():
    """Protects ARCH-007 & TEST-09: Verifies DNS pinning rule is passed via --host-resolver-rules."""
    args = CrawlerService.build_launch_args(
        pinned_host="scholarships.example.edu",
        pinned_ip="93.184.216.34",
    )
    expected_rule = "--host-resolver-rules=MAP scholarships.example.edu 93.184.216.34"
    assert expected_rule in args


# [OMA-W005-T009] Test route handler sub-request interception and Anti-SSRF blocking
@pytest.mark.asyncio
async def test_route_interception_ssrf_and_trackers():
    """Protects ARCH-007 & TEST-09: Intercepts sub-requests to block private IPs, trackers, and heavy media."""
    # 1. Block private IP SSRF attempt
    route_ssrf = MagicMock()
    route_ssrf.abort = AsyncMock()
    route_ssrf.continue_ = AsyncMock()
    req_ssrf = MagicMock()
    req_ssrf.url = "http://127.0.0.1:8080/internal/secret"
    req_ssrf.resource_type = "fetch"
    route_ssrf.request = req_ssrf

    await CrawlerService._handle_route_interception(route_ssrf)
    route_ssrf.abort.assert_awaited_once_with("blockedbyclient")
    route_ssrf.continue_.assert_not_awaited()

    # 2. Block tracking network sub-request
    route_tracker = MagicMock()
    route_tracker.abort = AsyncMock()
    route_tracker.continue_ = AsyncMock()
    req_tracker = MagicMock()
    req_tracker.url = "https://www.google-analytics.com/analytics.js"
    req_tracker.resource_type = "script"
    route_tracker.request = req_tracker

    await CrawlerService._handle_route_interception(route_tracker)
    route_tracker.abort.assert_awaited_once_with("blockedbyclient")
    route_tracker.continue_.assert_not_awaited()

    # 3. Block heavy media when block_media=True
    route_media = MagicMock()
    route_media.abort = AsyncMock()
    route_media.continue_ = AsyncMock()
    req_media = MagicMock()
    req_media.url = "https://scholarships.example.edu/banner.png"
    req_media.resource_type = "image"
    route_media.request = req_media

    await CrawlerService._handle_route_interception(route_media, block_media=True)
    route_media.abort.assert_awaited_once_with("blockedbyclient")
    route_media.continue_.assert_not_awaited()

    # 4. Allow legitimate public sub-request
    route_ok = MagicMock()
    route_ok.abort = AsyncMock()
    route_ok.continue_ = AsyncMock()
    req_ok = MagicMock()
    req_ok.url = "http://93.184.216.34/api/grants.json"
    req_ok.resource_type = "fetch"
    route_ok.request = req_ok

    await CrawlerService._handle_route_interception(route_ok, block_media=False)
    route_ok.abort.assert_not_awaited()
    route_ok.continue_.assert_awaited_once()


def _make_route_mock(url: str, resource_type: str = "fetch") -> MagicMock:
    route = MagicMock()
    route.abort = AsyncMock()
    route.continue_ = AsyncMock()
    req = MagicMock()
    req.url = url
    req.resource_type = resource_type
    route.request = req
    return route


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resolved_ip",
    ["10.0.0.1", "169.254.169.254"],
)
async def test_route_interception_aborts_on_private_or_link_local_dns_resolution(
    resolved_ip: str,
):
    """Aborts sub-request when async DNS resolution returns a private or link-local IP."""
    import asyncio
    import socket

    route = _make_route_mock("https://rebind.example.edu/api/data")
    addr_info = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolved_ip, 443)),
    ]

    with patch.object(
        asyncio.get_running_loop(),
        "getaddrinfo",
        new=AsyncMock(return_value=addr_info),
    ):
        await CrawlerService._handle_route_interception(route, block_media=False)

    route.abort.assert_awaited_once_with("blockedbyclient")
    route.continue_.assert_not_awaited()


@pytest.mark.asyncio
async def test_route_interception_allows_public_dns_resolution():
    """Allows sub-request when async DNS resolution returns a public IP."""
    import asyncio
    import socket

    route = _make_route_mock("https://scholarships.example.edu/api/data")
    addr_info = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
    ]

    with patch.object(
        asyncio.get_running_loop(),
        "getaddrinfo",
        new=AsyncMock(return_value=addr_info),
    ):
        await CrawlerService._handle_route_interception(route, block_media=False)

    route.abort.assert_not_awaited()
    route.continue_.assert_awaited_once()


@pytest.mark.asyncio
async def test_route_interception_fails_closed_on_dns_resolution_error():
    """Aborts sub-request (fail-closed) when async DNS resolution raises an error."""
    import asyncio
    import socket

    route = _make_route_mock("https://unresolvable.example.edu/api/data")

    with patch.object(
        asyncio.get_running_loop(),
        "getaddrinfo",
        new=AsyncMock(side_effect=socket.gaierror("DNS lookup failed")),
    ):
        await CrawlerService._handle_route_interception(route, block_media=False)

    route.abort.assert_awaited_once_with("blockedbyclient")
    route.continue_.assert_not_awaited()


# [OMA-W005-T010] Test client-side JavaScript multi-tab unhiding on HTML markup
def test_unhide_tabs_in_html():
    """Protects UC-08 & TEST-08: Verifies static DOM-level unhiding for .tab-pane and [role='tabpanel']."""
    html_input = """
    <div class="tabs-container">
        <div class="tab-pane fade" id="overview" style="display: none;">Overview Content</div>
        <div role="tabpanel" class="hidden" hidden aria-hidden="true" style="visibility: hidden;">Eligibility Content</div>
        <div class="accordion-collapse collapse">Benefits Content</div>
    </div>
    """

    unhidden_html = CrawlerService.unhide_tabs_in_html(html_input)

    # .tab-pane has active, show, in added and fade removed; display: none replaced with display: block
    assert "active" in unhidden_html
    assert "show" in unhidden_html
    assert "in" in unhidden_html
    assert "display: block;" in unhidden_html

    # [role="tabpanel"] has hidden attribute removed and aria-hidden="false"
    assert 'aria-hidden="false"' in unhidden_html
    assert "visibility: visible;" in unhidden_html
    assert 'hidden=""' not in unhidden_html


# [OMA-W005-T010] Test client-side multi-tab script execution in Playwright Page
@pytest.mark.asyncio
async def test_unhide_tabs_in_page():
    """Protects UC-08 & TEST-08: Verifies page.evaluate is invoked with JS_UNHIDE_TABS_SCRIPT."""
    mock_page = MagicMock()
    mock_page.evaluate = AsyncMock()

    await CrawlerService.unhide_tabs_in_page(mock_page)

    mock_page.evaluate.assert_awaited_once_with(JS_UNHIDE_TABS_SCRIPT)


# [OMA-W005-T010] Test multi-page article sub-page link extraction
def test_extract_subpage_link():
    """Protects UC-09 & TEST-09: Verifies next subpage link extraction across CSS classes and multilingual labels."""
    base_url = "https://scholarships.example.edu/article/1"

    # Explicit selector
    html_custom = (
        '<div class="custom-pager"><a href="/article/1/p2">Next Part</a></div>'
    )
    link = CrawlerService.extract_subpage_link(
        html_custom, base_url, subpage_selector=".custom-pager a"
    )
    assert link == "https://scholarships.example.edu/article/1/p2"

    # Standard selector a.next
    html_standard = (
        '<div class="page-links"><a class="next" href="page2.html">2</a></div>'
    )
    link_std = CrawlerService.extract_subpage_link(html_standard, base_url)
    assert link_std == "https://scholarships.example.edu/article/page2.html"

    # Arabic label link "الصفحة التالية"
    html_arabic = '<div class="pager"><a href="/grant/part-2">الصفحة التالية</a></div>'
    link_ar = CrawlerService.extract_subpage_link(
        html_arabic, "https://scholarships.example.edu/grant"
    )
    assert link_ar == "https://scholarships.example.edu/grant/part-2"

    # No subpage link present
    html_none = "<article><p>Single page announcement</p></article>"
    assert CrawlerService.extract_subpage_link(html_none, base_url) is None


# [OMA-W005-T010] Test multi-page virtual DOM concatenation
def test_concatenate_virtual_dom():
    """Protects UC-09 & TEST-09: Concatenates sub-pages into unified DOM with lineage tracking wrappers."""
    page_1 = """
    <html><body>
        <article class="entry-content">
            <h1>Scholarship Overview</h1>
            <p>Page 1 paragraph</p>
        </article>
    </body></html>
    """
    page_2 = """
    <html><body>
        <article class="entry-content">
            <h2>Eligibility Criteria</h2>
            <p>Page 2 paragraph</p>
        </article>
    </body></html>
    """

    virtual_dom = CrawlerService.concatenate_virtual_dom([page_1, page_2])

    assert "Scholarship Overview" in virtual_dom
    assert "Eligibility Criteria" in virtual_dom
    assert 'class="afaq-subpage-section"' in virtual_dom
    assert 'data-page="2"' in virtual_dom
    assert 'data-tree-depth="1"' in virtual_dom


# [OMA-W005-T014] Test Cloudflare and anti-bot challenge DOM detection
def test_detect_access_challenge():
    """Protects UC-12 & TEST-12: Verifies detection of Turnstile, CAPTCHA, and Cloudflare challenge tokens."""
    challenge_html_turnstile = (
        '<html><body><div id="cf-turnstile">Checking browser</div></body></html>'
    )
    challenge_html_title = "<html><head><title>Just a Moment...</title></head></html>"
    clean_html = "<html><body><h1>King Fahd University Scholarship</h1></body></html>"

    assert CrawlerService.detect_access_challenge(challenge_html_turnstile) is True
    assert CrawlerService.detect_access_challenge(challenge_html_title) is True
    assert CrawlerService.detect_access_challenge(clean_html) is False
    assert CrawlerService.detect_access_challenge("") is False


# [OMA-W005-T014] Test HTTP 429/503 rate-limiting cooldown check
def test_check_rate_limit():
    """Protects UC-13 & TEST-13: Verifies HTTP 429 with Retry-After > 300s raises RateLimitedCooldownError."""
    # HTTP 429 with Retry-After: 600s -> raises RateLimitedCooldownError
    with pytest.raises(RateLimitedCooldownError) as exc_info:
        CrawlerService.check_rate_limit(429, {"Retry-After": "600"})
    assert exc_info.value.code == ERR_RATE_LIMITED_COOLDOWN
    assert exc_info.value.cool_down_seconds == 600.0

    # HTTP 429 with Retry-After: 60s (<= 300s) -> does not trigger long cooldown exception
    CrawlerService.check_rate_limit(429, {"Retry-After": "60"})

    # HTTP 200 -> does not raise
    CrawlerService.check_rate_limit(200, {})


# [OMA-W005-T014] Test crawl_page full lifecycle with mocked Playwright and LinkValidatorService
@pytest.mark.asyncio
async def test_crawl_page_happy_path():
    """Protects UC-01 & TEST-01: Verifies crawl_page runs Playwright browser within concurrency lock."""
    service = CrawlerService(
        settings=Settings(
            crawler_http_first_enabled=False,
            crawler_default_rate_limit_delay_sec=0.0,
            _env_file=None,  # type: ignore[call-arg]
        )
    )

    validated_dummy = ValidatedUrl(
        original_url="https://scholarships.example.edu/list",
        canonical_url="https://scholarships.example.edu/list",
        scheme="https",
        host="scholarships.example.edu",
        port=443,
        resolved_ip="93.184.216.34",
        is_https=True,
        dns_pinned_rule="--host-resolver-rules=MAP scholarships.example.edu 93.184.216.34",
    )

    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.headers = {"content-type": "text/html"}

    mock_page = MagicMock()
    mock_page.goto = AsyncMock(return_value=mock_resp)
    mock_page.content = AsyncMock(
        return_value="<html><body><h1>Scholarships Catalog</h1></body></html>"
    )
    mock_page.route = AsyncMock()
    mock_page.close = AsyncMock()

    mock_context = MagicMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.close = AsyncMock()

    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock()

    mock_playwright_cm = MagicMock()
    mock_playwright_cm.chromium.launch = AsyncMock(return_value=mock_browser)

    with (
        patch(
            "src.modules.security.services.link_validator_service.LinkValidatorService.validate_url",
            new_callable=AsyncMock,
            return_value=validated_dummy,
        ),
        patch(
            "src.modules.scraping.services.crawler_service.async_playwright"
        ) as mock_ap,
    ):
        mock_ap.return_value.__aenter__.return_value = mock_playwright_cm

        try:
            res = await service.crawl_page("https://scholarships.example.edu/list")

            assert isinstance(res, CrawlResult)
            assert res.status_code == 200
            assert "Scholarships Catalog" in res.html
            assert res.resolved_ip == "93.184.216.34"
            assert res.subpage_count == 1
            assert len(res.lineage_records) == 1
        finally:
            await service.close()


# [OMA-W005-T014] Test crawl_page raising AccessChallengeBlockedError when bot challenge detected
@pytest.mark.asyncio
async def test_crawl_page_raises_on_bot_challenge():
    """Protects UC-12 & TEST-12: Verifies AccessChallengeBlockedError raised when challenge DOM encountered."""
    service = CrawlerService(
        settings=Settings(
            crawler_http_first_enabled=False,
            crawler_default_rate_limit_delay_sec=0.0,
            _env_file=None,  # type: ignore[call-arg]
        )
    )

    validated_dummy = ValidatedUrl(
        original_url="https://scholarships.example.edu/blocked",
        canonical_url="https://scholarships.example.edu/blocked",
        scheme="https",
        host="scholarships.example.edu",
        port=443,
        resolved_ip="93.184.216.34",
        is_https=True,
        dns_pinned_rule="--host-resolver-rules=MAP scholarships.example.edu 93.184.216.34",
    )

    mock_resp = MagicMock()
    mock_resp.status = 403
    mock_resp.headers = {}

    challenge_dom = "<html><head><title>Just a Moment...</title></head><body>cf-turnstile</body></html>"

    mock_page = MagicMock()
    mock_page.goto = AsyncMock(return_value=mock_resp)
    mock_page.content = AsyncMock(return_value=challenge_dom)
    mock_page.route = AsyncMock()
    mock_page.close = AsyncMock()

    mock_context = MagicMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.close = AsyncMock()

    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock()

    mock_playwright_cm = MagicMock()
    mock_playwright_cm.chromium.launch = AsyncMock(return_value=mock_browser)

    with (
        patch(
            "src.modules.security.services.link_validator_service.LinkValidatorService.validate_url",
            new_callable=AsyncMock,
            return_value=validated_dummy,
        ),
        patch(
            "src.modules.scraping.services.crawler_service.async_playwright"
        ) as mock_ap,
    ):
        mock_ap.return_value.__aenter__.return_value = mock_playwright_cm

        try:
            with pytest.raises(AccessChallengeBlockedError) as exc_info:
                await service.crawl_page("https://scholarships.example.edu/blocked")

            assert exc_info.value.code == ERR_ACCESS_CHALLENGE_BLOCKED
        finally:
            await service.close()


# [OMA-W005-T010] Test multi-page article recursion enforces 5-page depth cap (depth <= 4)
@pytest.mark.asyncio
async def test_crawl_page_multipage_depth_cap():
    """Protects UC-09 & TEST-09: Verifies multi-page crawl halts at max_subpages (5 pages total, depth <= 4)."""
    service = CrawlerService()

    validated_dummy = ValidatedUrl(
        original_url="https://scholarships.example.edu/article/part1",
        canonical_url="https://scholarships.example.edu/article/part1",
        scheme="https",
        host="scholarships.example.edu",
        port=443,
        resolved_ip="93.184.216.34",
        is_https=True,
        dns_pinned_rule="--host-resolver-rules=MAP scholarships.example.edu 93.184.216.34",
    )

    # Generate sequential page content with next link on each
    def page_content_generator(url: str):
        # Always includes a link to the "next" subpage
        current_num = 1
        for i in range(1, 10):
            if f"part{i}" in url:
                current_num = i
                break
        next_num = current_num + 1
        return (
            f"<html><body><article><h1>Section {current_num}</h1>"
            f'<div class="page-links"><a class="next" href="/article/part{next_num}">Next</a></div>'
            "</article></body></html>"
        )

    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.headers = {}

    current_url = "https://scholarships.example.edu/article/part1"

    async def mock_goto(target_url, **kwargs):
        nonlocal current_url
        current_url = target_url
        return mock_resp

    async def mock_content():
        return page_content_generator(current_url)

    mock_page = MagicMock()
    mock_page.goto = AsyncMock(side_effect=mock_goto)
    mock_page.content = AsyncMock(side_effect=mock_content)
    mock_page.route = AsyncMock()
    mock_page.close = AsyncMock()

    mock_context = MagicMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.close = AsyncMock()

    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock()

    mock_playwright_cm = MagicMock()
    mock_playwright_cm.chromium.launch = AsyncMock(return_value=mock_browser)

    with (
        patch(
            "src.modules.security.services.link_validator_service.LinkValidatorService.validate_url",
            new_callable=AsyncMock,
            return_value=validated_dummy,
        ),
        patch(
            "src.modules.scraping.services.crawler_service.async_playwright"
        ) as mock_ap,
    ):
        mock_ap.return_value.__aenter__.return_value = mock_playwright_cm

        res = await service.crawl_page(
            url="https://scholarships.example.edu/article/part1",
            has_multi_page=True,
            max_subpages=5,
        )

        # Enforces hard cap of 5 pages total (depth <= 4)
        assert res.subpage_count == 5
        assert len(res.lineage_records) == 5
        assert res.lineage_records[0]["tree_depth"] == 0
        assert res.lineage_records[-1]["tree_depth"] == 4
        # Verify virtual DOM contains concatenated pages
        assert "Section 1" in res.html
        assert "Section 5" in res.html
        assert "Section 6" not in res.html
        await service.close()


@pytest.mark.asyncio
async def test_crawl_page_http_first_success_skips_playwright():
    """Verifies HTTP-first 200 HTML response completes without launching Playwright."""
    service = CrawlerService(
        settings=Settings(
            crawler_http_first_enabled=True,
            crawler_default_rate_limit_delay_sec=0.0,
            _env_file=None,  # type: ignore[call-arg]
        )
    )
    validated_dummy = ValidatedUrl(
        original_url="https://scholarships.example.edu/grant-1",
        canonical_url="https://scholarships.example.edu/grant-1",
        scheme="https",
        host="scholarships.example.edu",
        port=443,
        resolved_ip="93.184.216.34",
        is_https=True,
        dns_pinned_rule="--host-resolver-rules=MAP scholarships.example.edu 93.184.216.34",
    )
    static_html = (
        "<html><body><article><h1>Chevening Graduate Scholarship</h1>"
        "<p>Fully funded postgraduate award covering tuition fees, living expenses, "
        "and return airfare for international leaders.</p></article></body></html>"
    )
    seen_requests: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url), request.headers.get("host")))
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text=static_html,
        )

    service._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )

    with (
        patch.object(
            LinkValidatorService,
            "validate_url",
            new=AsyncMock(return_value=validated_dummy),
        ),
        patch(
            "src.modules.scraping.services.crawler_service.async_playwright"
        ) as mock_ap,
    ):
        try:
            res = await service.crawl_page(
                "https://scholarships.example.edu/grant-1",
                root_listing_id="listing-1",
            )
            assert res.status_code == 200
            assert res.canonical_url == "https://scholarships.example.edu/grant-1"
            assert res.resolved_ip == "93.184.216.34"
            assert "Chevening Graduate Scholarship" in res.html
            assert res.lineage_records[0]["root_listing_id"] == "listing-1"
            assert seen_requests == [
                ("https://93.184.216.34/grant-1", "scholarships.example.edu")
            ]
            mock_ap.assert_not_called()
        finally:
            await service.close()


@pytest.mark.asyncio
async def test_crawl_page_http_first_redirect_rejects_ssrf_hop():
    """Verifies HTTP-first validates each redirect hop and blocks private IP SSRF targets."""
    service = CrawlerService(
        settings=Settings(
            crawler_http_first_enabled=True,
            crawler_default_rate_limit_delay_sec=0.0,
            _env_file=None,  # type: ignore[call-arg]
        )
    )
    validated_initial = ValidatedUrl(
        original_url="https://scholarships.example.edu/redirect",
        canonical_url="https://scholarships.example.edu/redirect",
        scheme="https",
        host="scholarships.example.edu",
        port=443,
        resolved_ip="93.184.216.34",
        is_https=True,
        dns_pinned_rule="--host-resolver-rules=MAP scholarships.example.edu 93.184.216.34",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/"},
        )

    service._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )

    orig_validate = LinkValidatorService.validate_url

    async def validate_hop(url: str, **kwargs: object) -> ValidatedUrl:
        if url == "https://scholarships.example.edu/redirect":
            return validated_initial
        return await orig_validate(url, **kwargs)  # type: ignore[arg-type]

    with (
        patch.object(LinkValidatorService, "validate_url", side_effect=validate_hop),
        patch(
            "src.modules.scraping.services.crawler_service.async_playwright"
        ) as mock_ap,
    ):
        try:
            with pytest.raises(SSRFAttemptBlockedError):
                await service.crawl_page("https://scholarships.example.edu/redirect")
            mock_ap.assert_not_called()
        finally:
            await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["http_403", "js_shell"])
async def test_crawl_page_http_first_falls_back_to_playwright(trigger: str):
    """Verifies HTTP-first falls back to Playwright on HTTP 403 or JS-rendered SPA shells."""
    service = CrawlerService(
        settings=Settings(
            crawler_http_first_enabled=True,
            crawler_default_rate_limit_delay_sec=0.0,
            _env_file=None,  # type: ignore[call-arg]
        )
    )
    validated_dummy = ValidatedUrl(
        original_url="https://scholarships.example.edu/spa",
        canonical_url="https://scholarships.example.edu/spa",
        scheme="https",
        host="scholarships.example.edu",
        port=443,
        resolved_ip="93.184.216.34",
        is_https=True,
        dns_pinned_rule="--host-resolver-rules=MAP scholarships.example.edu 93.184.216.34",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if trigger == "http_403":
            return httpx.Response(
                403, headers={"content-type": "text/html"}, text="Denied"
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text='<html><body><div id="root"></div><script src="/app.js"></script></body></html>',
        )

    service._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )

    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.headers = {"content-type": "text/html"}

    mock_page = MagicMock()
    mock_page.goto = AsyncMock(return_value=mock_resp)
    mock_page.content = AsyncMock(
        return_value="<html><body><h1>Rendered Scholarship</h1></body></html>"
    )
    mock_page.route = AsyncMock()
    mock_page.close = AsyncMock()

    mock_context = MagicMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.close = AsyncMock()

    mock_browser = MagicMock()
    mock_browser.is_connected = MagicMock(return_value=True)
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock()

    mock_playwright_cm = MagicMock()
    mock_playwright_cm.chromium.launch = AsyncMock(return_value=mock_browser)

    with (
        patch.object(
            LinkValidatorService,
            "validate_url",
            new=AsyncMock(return_value=validated_dummy),
        ),
        patch(
            "src.modules.scraping.services.crawler_service.async_playwright"
        ) as mock_ap,
    ):
        mock_ap.return_value.__aenter__.return_value = mock_playwright_cm
        try:
            res = await service.crawl_page("https://scholarships.example.edu/spa")
            assert res.status_code == 200
            assert "Rendered Scholarship" in res.html
            mock_playwright_cm.chromium.launch.assert_awaited_once()
        finally:
            await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("resource_type", ["stylesheet", "websocket"])
async def test_route_interception_block_heavy_assets(resource_type: str):
    """Verifies block_heavy_assets=True aborts stylesheet and websocket sub-requests."""
    blocked_route = _make_route_mock(
        "https://93.184.216.34/assets/app", resource_type=resource_type
    )
    await CrawlerService._handle_route_interception(
        blocked_route, block_media=True, block_heavy_assets=True
    )
    blocked_route.abort.assert_awaited_once_with("blockedbyclient")
    blocked_route.continue_.assert_not_awaited()

    allowed_route = _make_route_mock(
        "https://93.184.216.34/assets/app", resource_type=resource_type
    )
    await CrawlerService._handle_route_interception(
        allowed_route, block_media=True, block_heavy_assets=False
    )
    allowed_route.abort.assert_not_awaited()
    allowed_route.continue_.assert_awaited_once()


@pytest.mark.asyncio
async def test_shared_browser_pool_reuse_recycle_and_close():
    """Verifies Playwright Browser is reused across crawls, recycled at limit, and closed on close()."""
    service = CrawlerService(
        settings=Settings(
            crawler_http_first_enabled=False,
            crawler_browser_recycle_pages=2,
            crawler_default_rate_limit_delay_sec=0.0,
            _env_file=None,  # type: ignore[call-arg]
        )
    )
    validated_dummy = ValidatedUrl(
        original_url="https://scholarships.example.edu/pool",
        canonical_url="https://scholarships.example.edu/pool",
        scheme="https",
        host="scholarships.example.edu",
        port=443,
        resolved_ip="93.184.216.34",
        is_https=True,
        dns_pinned_rule="--host-resolver-rules=MAP scholarships.example.edu 93.184.216.34",
    )

    def _make_browser() -> MagicMock:
        resp = MagicMock(status=200, headers={"content-type": "text/html"})
        page = MagicMock()
        page.goto = AsyncMock(return_value=resp)
        page.content = AsyncMock(return_value="<html><body><h1>Ok</h1></body></html>")
        page.route = AsyncMock()
        page.close = AsyncMock()

        ctx = MagicMock()
        ctx.new_page = AsyncMock(return_value=page)
        ctx.close = AsyncMock()

        browser = MagicMock()
        browser.is_connected = MagicMock(return_value=True)
        browser.new_context = AsyncMock(return_value=ctx)
        browser.close = AsyncMock()
        return browser

    browser_1 = _make_browser()
    browser_2 = _make_browser()

    mock_playwright = MagicMock()
    mock_playwright.chromium.launch = AsyncMock(side_effect=[browser_1, browser_2])
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_playwright)
    mock_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        patch.object(
            LinkValidatorService,
            "validate_url",
            new=AsyncMock(return_value=validated_dummy),
        ),
        patch(
            "src.modules.scraping.services.crawler_service.async_playwright",
            return_value=mock_cm,
        ),
    ):
        # Crawl 1: launches browser_1 and keeps it pooled
        await service.crawl_page("https://scholarships.example.edu/pool")
        assert mock_playwright.chromium.launch.await_count == 1
        browser_1.close.assert_not_awaited()

        # Crawl 2: reuses browser_1, then recycles/closes it at recycle_pages=2
        await service.crawl_page("https://scholarships.example.edu/pool")
        assert mock_playwright.chromium.launch.await_count == 1
        browser_1.close.assert_awaited_once()

        # Crawl 3: launches browser_2 and keeps it pooled until close()
        await service.crawl_page("https://scholarships.example.edu/pool")
        assert mock_playwright.chromium.launch.await_count == 2
        browser_2.close.assert_not_awaited()

        await service.close()
        browser_2.close.assert_awaited_once()
        mock_cm.__aexit__.assert_awaited_once()


@pytest.mark.parametrize(
    ("host", "port", "expected_allowed"),
    [
        ("scholarships.example.edu", 80, True),
        ("scholarships.example.edu", 443, True),
        ("scholarships.example.edu", None, True),
        ("93.184.216.34", 443, True),
        ("93.184.216.34", 8080, False),
        ("scholarships.example.edu", 8443, False),
        ("scholarships.example.edu", 22, False),
        ("127.0.0.1", 80, False),
        ("::1", 443, False),
        ("localhost", 80, False),
        ("sub.localhost", 80, False),
        ("internal.local", 443, False),
        ("metadata.internal", 80, False),
        ("10.0.0.1", 443, False),
        ("169.254.169.254", 80, False),
    ],
)
def test_check_ssrf_target_port_and_private_host_policies(
    host: str, port: int | None, expected_allowed: bool
) -> None:
    """Blocks non-80/443 ports on public hosts/IPs and blocks loopback/private targets."""
    allowed, _, loopback_allowed = _check_ssrf_target(host, port)
    assert allowed is expected_allowed
    assert loopback_allowed is False


@pytest.mark.asyncio
async def test_ssrf_forward_proxy_pins_dns_and_handles_connect_and_malformed() -> None:
    """Verifies _SSRFForwardProxy pins DNS via resolve_public_ip and handles CONNECT/malformed cleanly."""
    proxy = _SSRFForwardProxy()
    port = await proxy.start()

    async def _send_raw(payload: bytes) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(payload)
            await writer.drain()
            return await asyncio.wait_for(reader.read(4096), timeout=2.0)
        finally:
            writer.close()
            await writer.wait_closed()

    try:
        # 1. Malformed request line -> 400 Bad Request
        resp_malformed = await _send_raw(b"MALFORMED_LINE\r\n\r\n")
        assert resp_malformed.startswith(b"HTTP/1.1 400 Bad Request")

        # 2. Malformed CONNECT target -> 400 Bad Request
        resp_bad_connect = await _send_raw(b"CONNECT badtarget HTTP/1.1\r\n\r\n")
        assert resp_bad_connect.startswith(b"HTTP/1.1 400 Bad Request")

        # 3. Non-80/443 port and loopback targets rejected before DNS resolution
        with patch.object(
            LinkValidatorService,
            "resolve_public_ip",
            new=AsyncMock(
                side_effect=AssertionError("Must not resolve blocked target")
            ),
        ):
            resp_bad_port = await _send_raw(
                b"CONNECT scholarships.example.edu:8443 HTTP/1.1\r\n\r\n"
            )
            assert resp_bad_port.startswith(b"HTTP/1.1 403 Forbidden")

            resp_loopback = await _send_raw(b"CONNECT 127.0.0.1:80 HTTP/1.1\r\n\r\n")
            assert resp_loopback.startswith(b"HTTP/1.1 403 Forbidden")

        # 4. Valid CONNECT resolves via resolve_public_ip and dials the pinned IP
        upstream_reader = asyncio.StreamReader()
        upstream_reader.feed_data(b"TUNNELED_OK")
        upstream_reader.feed_eof()

        upstream_writer = MagicMock()
        upstream_writer.is_closing = MagicMock(return_value=False)
        upstream_writer.can_write_eof = MagicMock(return_value=False)
        upstream_writer.write = MagicMock()
        upstream_writer.drain = AsyncMock()
        upstream_writer.close = MagicMock()
        upstream_writer.wait_closed = AsyncMock()

        orig_open_connection = asyncio.open_connection
        dialed_upstreams: list[tuple[str, int]] = []

        async def _fake_open_connection(host: str, target_port: int, **kwargs: object):
            if host == "127.0.0.1" and target_port == port:
                return await orig_open_connection(host, target_port, **kwargs)
            dialed_upstreams.append((host, target_port))
            return upstream_reader, upstream_writer

        client_reader, client_writer = await orig_open_connection("127.0.0.1", port)
        try:
            with (
                patch.object(
                    LinkValidatorService,
                    "resolve_public_ip",
                    new=AsyncMock(return_value="93.184.216.34"),
                ) as mock_resolve,
                patch.object(
                    crawler_service_module.asyncio,
                    "open_connection",
                    side_effect=_fake_open_connection,
                ),
            ):
                client_writer.write(
                    b"CONNECT scholarships.example.edu:443 HTTP/1.1\r\n"
                    b"Host: scholarships.example.edu:443\r\n\r\n"
                )
                await client_writer.drain()
                tunnel_data = await asyncio.wait_for(
                    client_reader.read(4096), timeout=2.0
                )

            mock_resolve.assert_awaited_once_with("scholarships.example.edu", 443)
            assert dialed_upstreams == [("93.184.216.34", 443)]
            assert b"HTTP/1.1 200 Connection Established\r\n\r\n" in tunnel_data
            assert b"TUNNELED_OK" in tunnel_data
        finally:
            client_writer.close()
            await client_writer.wait_closed()

        # 5. Pre-pinned host reuses cached IP without invoking resolve_public_ip
        proxy.pin_host("pinned.example.edu", 443, "93.184.216.34")
        with patch.object(
            LinkValidatorService,
            "resolve_public_ip",
            new=AsyncMock(side_effect=AssertionError("Must reuse pinned IP")),
        ):
            assert (
                await proxy._resolve_target_ip("pinned.example.edu", 443)
                == "93.184.216.34"
            )
    finally:
        await proxy.close()


@pytest.mark.asyncio
async def test_crawl_page_multipage_always_validates_same_host_subpages() -> None:
    """Always calls LinkValidatorService.validate_url on subpages even when subpage_host == pinned_host."""
    service = CrawlerService(
        settings=Settings(
            crawler_http_first_enabled=False,
            crawler_default_rate_limit_delay_sec=0.0,
            _env_file=None,  # type: ignore[call-arg]
        )
    )

    def _validated(url: str) -> ValidatedUrl:
        return ValidatedUrl(
            original_url=url,
            canonical_url=url,
            scheme="https",
            host="scholarships.example.edu",
            port=443,
            resolved_ip="93.184.216.34",
            is_https=True,
            dns_pinned_rule="--host-resolver-rules=MAP scholarships.example.edu 93.184.216.34",
        )

    validated_urls: list[str] = []

    async def _validate_subpages(url: str, **_kwargs: object) -> ValidatedUrl:
        validated_urls.append(url)
        if url.endswith("/part3"):
            raise SSRFAttemptBlockedError("Blocked subpage redirect")
        return _validated(url)

    visited_navigations: list[str] = []
    mock_resp = MagicMock(status=200, headers={})

    async def _mock_goto(target_url: str, **_kwargs: object) -> MagicMock:
        visited_navigations.append(target_url)
        return mock_resp

    async def _mock_content() -> str:
        if visited_navigations[-1].endswith("/part1"):
            return (
                "<html><body><article><h1>Part 1</h1>"
                '<a class="next" href="/article/part2">Next</a>'
                "</article></body></html>"
            )
        return (
            "<html><body><article><h1>Part 2</h1>"
            '<a class="next" href="/article/part3">Next</a>'
            "</article></body></html>"
        )

    mock_page = MagicMock()
    mock_page.goto = AsyncMock(side_effect=_mock_goto)
    mock_page.content = AsyncMock(side_effect=_mock_content)
    mock_page.close = AsyncMock()

    mock_context = MagicMock()
    mock_context.route = AsyncMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.close = AsyncMock()

    mock_browser = MagicMock()
    mock_browser.is_connected = MagicMock(return_value=True)
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock()

    mock_playwright = MagicMock()
    mock_playwright.chromium.launch = AsyncMock(return_value=mock_browser)
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_playwright)
    mock_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        patch.object(
            LinkValidatorService,
            "validate_url",
            side_effect=_validate_subpages,
        ),
        patch(
            "src.modules.scraping.services.crawler_service.async_playwright",
            return_value=mock_cm,
        ),
    ):
        try:
            res = await service.crawl_page(
                url="https://scholarships.example.edu/article/part1",
                has_multi_page=True,
                max_subpages=5,
            )
        finally:
            await service.close()

    assert validated_urls == [
        "https://scholarships.example.edu/article/part1",
        "https://scholarships.example.edu/article/part2",
        "https://scholarships.example.edu/article/part3",
    ]
    assert visited_navigations == [
        "https://scholarships.example.edu/article/part1",
        "https://scholarships.example.edu/article/part2",
    ]
    assert res.subpage_count == 2


@pytest.mark.asyncio
async def test_fetch_via_http_aborts_oversized_stream_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Aborts streamed HTTP response exceeding MAX_HTTP_HTML_BYTES and falls back to Playwright."""
    monkeypatch.setattr(crawler_service_module, "MAX_HTTP_HTML_BYTES", 64)

    service = CrawlerService(
        settings=Settings(
            crawler_http_first_enabled=True,
            crawler_default_rate_limit_delay_sec=0.0,
            _env_file=None,  # type: ignore[call-arg]
        )
    )
    validated_dummy = ValidatedUrl(
        original_url="https://scholarships.example.edu/large",
        canonical_url="https://scholarships.example.edu/large",
        scheme="https",
        host="scholarships.example.edu",
        port=443,
        resolved_ip="93.184.216.34",
        is_https=True,
        dns_pinned_rule="--host-resolver-rules=MAP scholarships.example.edu 93.184.216.34",
    )

    chunks_yielded = 0

    class _OversizedStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal chunks_yielded
            for _ in range(5):
                chunks_yielded += 1
                yield b"x" * 32

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            stream=_OversizedStream(),
        )

    service._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )

    mock_resp = MagicMock(status=200, headers={"content-type": "text/html"})
    mock_page = MagicMock()
    mock_page.goto = AsyncMock(return_value=mock_resp)
    mock_page.content = AsyncMock(
        return_value="<html><body><h1>Playwright Fallback</h1></body></html>"
    )
    mock_page.close = AsyncMock()

    mock_context = MagicMock()
    mock_context.route = AsyncMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.close = AsyncMock()

    mock_browser = MagicMock()
    mock_browser.is_connected = MagicMock(return_value=True)
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock()

    mock_playwright = MagicMock()
    mock_playwright.chromium.launch = AsyncMock(return_value=mock_browser)
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_playwright)
    mock_cm.__aexit__ = AsyncMock(return_value=None)

    with (
        patch.object(
            LinkValidatorService,
            "validate_url",
            new=AsyncMock(return_value=validated_dummy),
        ),
        patch(
            "src.modules.scraping.services.crawler_service.async_playwright",
            return_value=mock_cm,
        ),
    ):
        try:
            res = await service.crawl_page("https://scholarships.example.edu/large")
        finally:
            await service.close()

    # Stream stopped once total_bytes (3 * 32 = 96) exceeded MAX_HTTP_HTML_BYTES (64).
    assert chunks_yielded == 3
    assert "Playwright Fallback" in res.html
    mock_playwright.chromium.launch.assert_awaited_once()


@pytest.mark.asyncio
async def test_fetch_via_http_clears_cookies_across_redirects_and_requests() -> None:
    """Shared httpx.AsyncClient never leaks Set-Cookie headers across redirect hops or requests."""
    service = CrawlerService(
        settings=Settings(
            crawler_http_first_enabled=True,
            crawler_default_rate_limit_delay_sec=0.0,
            _env_file=None,  # type: ignore[call-arg]
        )
    )
    seen_cookie_headers: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cookie_headers.append((str(request.url), request.headers.get("cookie")))
        if request.url.path == "/redirect":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://site-b.example.edu/target",
                    "Set-Cookie": "session=secret-a; Path=/",
                },
            )
        return httpx.Response(
            200,
            headers={
                "content-type": "text/html; charset=utf-8",
                "Set-Cookie": "track=secret-b; Path=/",
            },
            text="<html><body><article><h1>Clean Scholarship Page</h1>"
            "<p>Substantial static content avoiding JS shell heuristic detection.</p>"
            "</article></body></html>",
        )

    orig_async_client = httpx.AsyncClient
    mock_transport = httpx.MockTransport(handler)

    def _client_with_mock_transport(**kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = mock_transport
        return orig_async_client(**kwargs)  # type: ignore[arg-type]

    def _make_validated(url: str) -> ValidatedUrl:
        host = "site-a.example.edu" if "site-a" in url else "site-b.example.edu"
        return ValidatedUrl(
            original_url=url,
            canonical_url=url,
            scheme="https",
            host=host,
            port=443,
            resolved_ip="93.184.216.34",
            is_https=True,
            dns_pinned_rule=f"--host-resolver-rules=MAP {host} 93.184.216.34",
        )

    async def _fake_validate(url: str, **_kwargs: object) -> ValidatedUrl:
        return _make_validated(url)

    with (
        patch.object(
            crawler_service_module.httpx,
            "AsyncClient",
            side_effect=_client_with_mock_transport,
        ),
        patch.object(
            LinkValidatorService,
            "validate_url",
            side_effect=_fake_validate,
        ),
    ):
        try:
            await service.crawl_page("https://site-a.example.edu/redirect")
            client = await service._get_http_client()
            assert len(client.cookies) == 0

            await service.crawl_page("https://site-b.example.edu/other")
            assert len(client.cookies) == 0
        finally:
            await service.close()

    assert seen_cookie_headers == [
        ("https://93.184.216.34/redirect", None),
        ("https://93.184.216.34/target", None),
        ("https://93.184.216.34/other", None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_stage", ["page_close", "context_close"])
async def test_crawl_via_playwright_cancellation_during_cleanup_releases_browser(
    cancel_stage: str,
) -> None:
    """Cancellation during page.close() or context.close() still calls _release_browser cleanly."""
    service = CrawlerService(
        settings=Settings(
            crawler_http_first_enabled=False,
            crawler_default_rate_limit_delay_sec=0.0,
            _env_file=None,  # type: ignore[call-arg]
        )
    )
    validated_dummy = ValidatedUrl(
        original_url="https://scholarships.example.edu/cancel",
        canonical_url="https://scholarships.example.edu/cancel",
        scheme="https",
        host="scholarships.example.edu",
        port=443,
        resolved_ip="93.184.216.34",
        is_https=True,
        dns_pinned_rule="--host-resolver-rules=MAP scholarships.example.edu 93.184.216.34",
    )

    mock_resp = MagicMock(status=200, headers={"content-type": "text/html"})
    mock_page = MagicMock()
    mock_page.goto = AsyncMock(return_value=mock_resp)
    mock_page.content = AsyncMock(return_value="<html><body><h1>Ok</h1></body></html>")
    mock_page.close = AsyncMock(
        side_effect=asyncio.CancelledError() if cancel_stage == "page_close" else None
    )

    mock_context = MagicMock()
    mock_context.route = AsyncMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)
    mock_context.close = AsyncMock(
        side_effect=(
            asyncio.CancelledError() if cancel_stage == "context_close" else None
        )
    )

    mock_browser = MagicMock()
    mock_browser.is_connected = MagicMock(return_value=True)
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock()

    mock_playwright = MagicMock()
    mock_playwright.chromium.launch = AsyncMock(return_value=mock_browser)
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_playwright)
    mock_cm.__aexit__ = AsyncMock(return_value=None)

    orig_release = service._release_browser
    release_spy = AsyncMock(side_effect=orig_release)

    with (
        patch.object(
            LinkValidatorService,
            "validate_url",
            new=AsyncMock(return_value=validated_dummy),
        ),
        patch(
            "src.modules.scraping.services.crawler_service.async_playwright",
            return_value=mock_cm,
        ),
        patch.object(service, "_release_browser", new=release_spy),
    ):
        try:
            with pytest.raises(asyncio.CancelledError):
                await service.crawl_page("https://scholarships.example.edu/cancel")

            release_spy.assert_awaited_once()
            mock_context.close.assert_awaited_once()
            assert service._active_browser_users == 0
        finally:
            await service.close()
