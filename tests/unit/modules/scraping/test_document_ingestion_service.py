import io
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pypdf
import pytest

from src.modules.core.config.settings import Settings
from src.modules.scraping.services.document_ingestion_service import (
    DocumentIngestionService,
)
from src.modules.security.models import ValidatedUrl
from src.modules.security.services.link_validator_service import LinkValidatorService


def _make_validated_url(
    canonical_url: str,
    host: str,
    resolved_ip: str,
    *,
    scheme: str = "https",
    port: int = 443,
) -> ValidatedUrl:
    return ValidatedUrl(
        original_url=canonical_url,
        canonical_url=canonical_url,
        scheme=scheme,
        host=host,
        port=port,
        resolved_ip=resolved_ip,
        is_https=scheme == "https",
        redirect_hops=0,
        redirect_chain=[],
        dns_pinned_rule=f"--host-resolver-rules=MAP {host} {resolved_ip}",
    )


def _make_valid_pdf_bytes() -> bytes:
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_ingest_document_pins_initial_and_redirected_get_with_relative_resolution():
    """Asserts initial and redirected GETs are pinned to each freshly validated IP with preserved Host."""
    pdf_bytes = _make_valid_pdf_bytes()
    initial_url = "https://docs.example.edu/files/guide.pdf"
    redirected_url = "https://docs.example.edu/2026/final.pdf"

    seen_requests: list[tuple[str, str, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            (
                request.method,
                str(request.url),
                request.headers.get("Host"),
                request.extensions.get("sni_hostname"),
            )
        )
        if str(request.url) == "https://93.184.216.10/files/guide.pdf":
            return httpx.Response(302, headers={"Location": "../2026/final.pdf"})
        if str(request.url) == "https://93.184.216.20/2026/final.pdf":
            return httpx.Response(
                200,
                content=pdf_bytes,
                headers={"Content-Type": "application/pdf"},
            )
        return httpx.Response(404)

    validate_calls: list[tuple[str, bool]] = []

    async def fake_validate_url(
        raw_url: str, allow_redirects: bool = True, **_: Any
    ) -> ValidatedUrl:
        validate_calls.append((raw_url, allow_redirects))
        if raw_url == initial_url:
            return _make_validated_url(initial_url, "docs.example.edu", "93.184.216.10")
        if raw_url == redirected_url:
            return _make_validated_url(
                redirected_url, "docs.example.edu", "93.184.216.20"
            )
        raise AssertionError(f"Unexpected validate_url target: {raw_url}")

    fake_s3 = MagicMock()
    fake_s3.bucket_name = "test-bucket"
    fake_s3.upload_file = AsyncMock(return_value="s3://test-bucket/attachments/s1/x")

    transport = httpx.MockTransport(handler)
    settings = Settings(s3_bucket="test-bucket")

    with patch.object(
        LinkValidatorService, "validate_url", side_effect=fake_validate_url
    ):
        async with httpx.AsyncClient(transport=transport) as http_client:
            service = DocumentIngestionService(
                s3_client=fake_s3,
                http_client=http_client,
                settings=settings,
            )
            result = await service.ingest_document(
                attachment_url=initial_url,
                source_id="src-1",
            )

    assert validate_calls == [
        (initial_url, True),
        (redirected_url, False),
    ]
    assert seen_requests == [
        (
            "GET",
            "https://93.184.216.10/files/guide.pdf",
            "docs.example.edu",
            "docs.example.edu",
        ),
        (
            "GET",
            "https://93.184.216.20/2026/final.pdf",
            "docs.example.edu",
            "docs.example.edu",
        ),
    ]
    assert result.cached is False
    assert result.file_size == len(pdf_bytes)
    fake_s3.upload_file.assert_awaited_once()


@pytest.mark.asyncio
async def test_stream_download_pins_cross_host_redirect_to_fresh_ip():
    """Asserts cross-host redirect re-validates and pins to the new host's resolved IP."""
    seen_requests: list[tuple[str, str, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            (
                request.method,
                str(request.url),
                request.headers.get("Host"),
                request.extensions.get("sni_hostname"),
            )
        )
        if str(request.url) == "https://93.184.216.11/start.pdf":
            return httpx.Response(
                302,
                headers={"Location": "https://cdn.example.org/files/award.pdf"},
            )
        if str(request.url) == "https://93.184.216.22/files/award.pdf":
            return httpx.Response(200, content=b"pdf-payload")
        return httpx.Response(404)

    async def fake_resolve_host(host: str, port: int) -> str:
        if host == "cdn.example.org":
            return "93.184.216.22"
        raise AssertionError(f"Unexpected DNS lookup for host: {host}")

    transport = httpx.MockTransport(handler)
    service = DocumentIngestionService(settings=Settings(s3_bucket="test-bucket"))

    with patch.object(
        LinkValidatorService, "_resolve_host", side_effect=fake_resolve_host
    ):
        async with httpx.AsyncClient(transport=transport) as http_client:
            buffer, _ = await service._stream_download(
                http_client,
                "https://origin.example.edu/start.pdf",
                host="origin.example.edu",
                resolved_ip="93.184.216.11",
                scheme="https",
                port=443,
            )

    assert bytes(buffer) == b"pdf-payload"
    assert seen_requests == [
        (
            "GET",
            "https://93.184.216.11/start.pdf",
            "origin.example.edu",
            "origin.example.edu",
        ),
        (
            "GET",
            "https://93.184.216.22/files/award.pdf",
            "cdn.example.org",
            "cdn.example.org",
        ),
    ]
