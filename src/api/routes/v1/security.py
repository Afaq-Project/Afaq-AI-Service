# [OMA-W001-T005] Security diagnostic REST endpoint

import logging
import urllib.parse
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from src.api.dependencies import require_api_key
from src.modules.core.auth.models import ApiKeyInfo
from src.modules.security.exceptions import SecurityValidationError
from src.modules.security.models import InspectUrlRequest, InspectUrlResponse
from src.modules.security.services.link_validator_service import LinkValidatorService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/security", tags=["security"])


def _redact_query(query: str) -> str:
    """Redact all query parameter values while preserving parameter names."""
    if not query:
        return ""
    redacted_parts: list[str] = []
    for part in query.split("&"):
        if "=" in part:
            key, _ = part.split("=", 1)
            redacted_parts.append(f"{key}=REDACTED")
        elif part:
            redacted_parts.append("REDACTED")
        else:
            redacted_parts.append("")
    return "&".join(redacted_parts)


def _redact_url_for_log(raw_url: str | None) -> str | None:
    """Redact credentials, query values, and fragments before logging user-provided URLs."""
    if raw_url is None:
        return None
    stripped = raw_url.strip()
    if not stripped:
        return ""

    try:
        parsed = urllib.parse.urlsplit(stripped)
    except ValueError:
        return "<redacted-invalid-url>"

    query = _redact_query(parsed.query)
    fragment = "REDACTED" if parsed.fragment else ""

    netloc = parsed.netloc
    if "@" in netloc:
        _, host_part = netloc.rsplit("@", 1)
        netloc = f"REDACTED@{host_part}"
    elif not netloc and "@" in parsed.path.split("/", 1)[0]:
        authority, *rest = parsed.path.split("/", 1)
        _, host_part = authority.rsplit("@", 1)
        redacted_path = f"REDACTED@{host_part}" + (f"/{rest[0]}" if rest else "")
        return urllib.parse.urlunsplit(("", "", redacted_path, query, fragment))

    return urllib.parse.urlunsplit(
        (parsed.scheme, netloc, parsed.path, query, fragment)
    )


# [OMA-W001-FIX-CYCLE-1] Inspect URL Diagnostic Route
@router.post(
    "/inspect-url",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "URL verified as safe"},
        400: {"description": "Security validation failure or blocked destination"},
        401: {"description": "Invalid or missing API key"},
        422: {"description": "Unprocessable entity schema failure"},
    },
)
async def inspect_url(
    payload: InspectUrlRequest,
    key_info: Annotated[ApiKeyInfo, Depends(require_api_key)],
) -> InspectUrlResponse:
    """Diagnostic route for pre-request URL inspection, Anti-SSRF verification,

    and Chromium DNS pinning rule derivation.
    """
    safe_url = _redact_url_for_log(payload.url)
    safe_base_url = _redact_url_for_log(payload.base_url)

    logger.info(
        "Client %s requested inspection for URL: %s (base_url=%s, allow_redirects=%s)",
        key_info.name,
        safe_url,
        safe_base_url,
        payload.allow_redirects,
    )

    try:
        validated_url = await LinkValidatorService.validate_url(
            raw_url=payload.url,
            base_url=payload.base_url,
            allow_redirects=payload.allow_redirects,
        )
        return InspectUrlResponse(
            status="success",
            data=validated_url,
            message="URL verified as safe.",
        )
    except SecurityValidationError as exc:
        logger.warning(
            "Security validation failed for URL %s: [%s] %s",
            safe_url,
            exc.error_code,
            exc.message,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=exc.message,
        ) from exc
