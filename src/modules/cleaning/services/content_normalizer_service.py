"""Phase 3a deterministic content, date, and funding normalization."""

from __future__ import annotations

import html
import re
import unicodedata
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from bs4 import BeautifulSoup, FeatureNotFound

from src.modules.cleaning.models import (
    DateNormalizationResult,
    FieldDiagnostic,
    FundingNormalizationResult,
    NormalizedOpportunityDraft,
    Phase2Assessment,
    TextNormalizationResult,
)

_HTML_TAG_HINT_RE = re.compile(r"<[a-zA-Z!/][^>]*>")
_HORIZONTAL_WS_RE = re.compile(r"[ \t\f\v]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_NUMERIC_TOKEN_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")
_AMOUNT_WITH_PREFIX_RE = re.compile(
    r"^(?P<cur>US\$|\$|€|£|﷼|[A-Za-z]{3})\s*(?P<num>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)$"
)
_AMOUNT_WITH_SUFFIX_RE = re.compile(
    r"^(?P<num>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(?P<cur>US\$|\$|€|£|﷼|[A-Za-z]{3})$"
)

_ISO_4217_CODES = frozenset(
    {
        "AED",
        "AUD",
        "BHD",
        "CAD",
        "CHF",
        "CNY",
        "DKK",
        "EGP",
        "EUR",
        "GBP",
        "HKD",
        "INR",
        "JOD",
        "JPY",
        "KRW",
        "KWD",
        "MAD",
        "MYR",
        "NOK",
        "NZD",
        "OMR",
        "QAR",
        "SAR",
        "SEK",
        "SGD",
        "TRY",
        "USD",
    }
)

_SYMBOL_TO_ISO = {
    "$": "USD",
    "US$": "USD",
    "€": "EUR",
    "£": "GBP",
    "﷼": "SAR",
}

_MIN_GREGORIAN_YEAR = 1900


class ContentNormalizerService:
    """Pure in-memory Phase 3a normalizer for text, dates, and funding."""

    def normalize(self, assessment: Phase2Assessment) -> NormalizedOpportunityDraft:
        """Normalize validated Phase 2 payload fields into a canonical draft."""
        parsed: dict[str, Any] = assessment.parsed_payload or {}
        diagnostics: list[FieldDiagnostic] = []

        title = self._norm_text_field("title", parsed.get("title"), diagnostics)
        description = self._norm_text_field(
            "description", parsed.get("description"), diagnostics
        )
        eligibility_text = self._norm_text_field(
            "eligibility_text", parsed.get("eligibility_text"), diagnostics
        )
        provider_name = self._norm_text_field(
            "provider_institution_name",
            parsed.get("provider_institution_name"),
            diagnostics,
        )
        opportunity_type = self._norm_text_field(
            "opportunity_type", parsed.get("opportunity_type_raw"), diagnostics
        )

        date_res = self.parse_iso_deadline(parsed.get("deadline_raw"))
        if date_res.status == "unchanged_ambiguous":
            diagnostics.append(
                FieldDiagnostic(
                    field_name="deadline",
                    status="unchanged_ambiguous",
                    message="Deadline could not be parsed as an unambiguous timezone-aware ISO date",
                )
            )

        funding_res = self.parse_funding(
            raw_amount=parsed.get("funding_amount_raw"),
            raw_currency=parsed.get("funding_currency_raw"),
            raw_desc=parsed.get("funding_description"),
        )
        if funding_res.status == "unchanged_ambiguous":
            diagnostics.append(
                FieldDiagnostic(
                    field_name="funding",
                    status="unchanged_ambiguous",
                    message="Funding amount or currency is ambiguous; structured fields left empty",
                )
            )

        app_url: str | None = None
        if (
            assessment.application_url_decision is not None
            and assessment.application_url_decision.is_valid
        ):
            app_url = assessment.application_url_decision.application_url

        raw_source_url = parsed.get("source_url") or assessment.metadata.source_url
        source_url = unicodedata.normalize("NFKC", str(raw_source_url)).strip()

        body_lang = (assessment.metadata.body_language or "").strip().lower()
        title_lang = (assessment.metadata.title_language or "").strip().lower()
        raw_lang = body_lang if body_lang and body_lang != "und" else title_lang
        language_code = raw_lang if raw_lang and raw_lang != "und" else None

        return NormalizedOpportunityDraft(
            title=title,
            description=description,
            eligibility_text=eligibility_text,
            application_url=app_url,
            source_url=source_url,
            funding_amount=funding_res.amount,
            funding_currency_code=funding_res.currency_code,
            funding_description=funding_res.description,
            deadline=date_res.normalized_date,
            is_remote=parsed.get("is_remote"),
            provider_institution_name=provider_name,
            opportunity_type=opportunity_type,
            eligible_countries=self._norm_list(parsed.get("eligible_countries")),
            study_locations=self._norm_list(parsed.get("study_locations")),
            education_levels=self._norm_list(parsed.get("education_levels")),
            majors=self._norm_list(parsed.get("majors")),
            special_statuses=self._norm_list(parsed.get("special_statuses")),
            language_code=language_code,
            diagnostics=diagnostics,
        )

    def normalize_plain_text(self, value: str | None) -> TextNormalizationResult:
        """Strip HTML/CSS/scripts, unescape entities, apply NFKC, and clean whitespace."""
        if value is None:
            return TextNormalizationResult(
                normalized_text=None, was_modified=False, diagnostics=[]
            )

        diagnostics: list[str] = []
        text = value

        unescaped = html.unescape(text)
        if unescaped != text:
            diagnostics.append("unescaped_entities")
            text = unescaped

        if _HTML_TAG_HINT_RE.search(text):
            text = self._strip_html(text)
            diagnostics.append("stripped_html")

        normalized = unicodedata.normalize("NFKC", text)
        cleaned = self._clean_control_and_whitespace(normalized)
        result_text = cleaned if cleaned else None
        was_modified = result_text != value

        return TextNormalizationResult(
            normalized_text=result_text,
            was_modified=was_modified,
            diagnostics=diagnostics,
        )

    def parse_iso_deadline(self, raw_value: str | None) -> DateNormalizationResult:
        """Parse timezone-aware ISO 8601 date to UTC; reject naive or ambiguous dates."""
        if raw_value is None or not raw_value.strip():
            return DateNormalizationResult(
                normalized_date=None, status="missing", raw_value=raw_value
            )

        cleaned = unicodedata.normalize("NFKC", raw_value).strip()
        try:
            parsed = datetime.fromisoformat(cleaned)
        except ValueError:
            return DateNormalizationResult(
                normalized_date=None,
                status="unchanged_ambiguous",
                raw_value=raw_value,
            )

        if (
            parsed.tzinfo is None
            or parsed.utcoffset() is None
            or parsed.year < _MIN_GREGORIAN_YEAR
        ):
            return DateNormalizationResult(
                normalized_date=None,
                status="unchanged_ambiguous",
                raw_value=raw_value,
            )

        return DateNormalizationResult(
            normalized_date=parsed.astimezone(UTC),
            status="normalized",
            raw_value=raw_value,
        )

    def parse_funding(
        self,
        raw_amount: Decimal | str | None,
        raw_currency: str | None,
        raw_desc: str | None,
    ) -> FundingNormalizationResult:
        """Extract non-negative Decimal amount and ISO 4217 currency when unambiguous."""
        desc_text = self.normalize_plain_text(raw_desc).normalized_text
        has_amount_input = self._has_non_blank(raw_amount)
        has_currency_input = self._has_non_blank(raw_currency)

        if not has_amount_input and not has_currency_input:
            status = "unchanged_ambiguous" if desc_text else "missing"
            return FundingNormalizationResult(
                amount=None,
                currency_code=None,
                description=desc_text,
                status=status,
            )

        amount, inline_currency = self._extract_amount_and_currency(raw_amount)
        currency_code = self._resolve_currency_code(
            raw_currency=raw_currency,
            inline_currency=inline_currency,
            has_valid_amount=amount is not None,
        )

        if amount is None or (has_currency_input and currency_code is None):
            return FundingNormalizationResult(
                amount=None,
                currency_code=None,
                description=desc_text,
                status="unchanged_ambiguous",
            )

        return FundingNormalizationResult(
            amount=amount,
            currency_code=currency_code,
            description=desc_text,
            status="normalized",
        )

    def _norm_text_field(
        self,
        field_name: str,
        raw_value: str | None,
        diagnostics: list[FieldDiagnostic],
    ) -> str | None:
        result = self.normalize_plain_text(raw_value)
        if result.was_modified and result.diagnostics:
            diagnostics.append(
                FieldDiagnostic(
                    field_name=field_name,
                    status="normalized",
                    message=", ".join(result.diagnostics),
                )
            )
        return result.normalized_text

    def _norm_list(self, items: list[str] | None) -> list[str]:
        if not items:
            return []
        cleaned_items: list[str] = []
        for item in items:
            norm = self.normalize_plain_text(item).normalized_text
            if norm:
                cleaned_items.append(norm)
        return cleaned_items

    @staticmethod
    def _strip_html(raw_html: str) -> str:
        # Strip NUL bytes before lxml parsing so lxml does not replace them with U+FFFD.
        sanitized = raw_html.replace("\x00", "")
        try:
            soup = BeautifulSoup(sanitized, "lxml")
        except FeatureNotFound:
            soup = BeautifulSoup(sanitized, "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        return soup.get_text(separator=" ")

    @staticmethod
    def _clean_control_and_whitespace(text: str) -> str:
        unified = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
        filtered = "".join(
            ch for ch in unified if ch == "\n" or unicodedata.category(ch) != "Cc"
        )
        lines = [
            _HORIZONTAL_WS_RE.sub(" ", line).strip() for line in filtered.split("\n")
        ]
        joined = "\n".join(line for line in lines if line)
        return _MULTI_NEWLINE_RE.sub("\n\n", joined).strip()

    @staticmethod
    def _has_non_blank(value: Decimal | str | None) -> bool:
        if value is None:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        return True

    def _extract_amount_and_currency(
        self, raw_amount: Decimal | str | None
    ) -> tuple[Decimal | None, str | None]:
        if raw_amount is None:
            return None, None
        if isinstance(raw_amount, Decimal):
            return self._quantize_non_negative(raw_amount), None

        cleaned = unicodedata.normalize("NFKC", raw_amount).strip()
        if not cleaned:
            return None, None

        if _NUMERIC_TOKEN_RE.match(cleaned):
            return self._parse_decimal_str(cleaned), None

        match = _AMOUNT_WITH_PREFIX_RE.match(cleaned) or _AMOUNT_WITH_SUFFIX_RE.match(
            cleaned
        )
        if not match:
            return None, None

        amount = self._parse_decimal_str(match.group("num"))
        if amount is None:
            return None, None
        inline_cur = self._normalize_currency_token(
            match.group("cur"), allow_symbol=True
        )
        return amount, inline_cur

    @staticmethod
    def _parse_decimal_str(raw_num: str) -> Decimal | None:
        try:
            value = Decimal(raw_num.replace(",", ""))
        except InvalidOperation:
            return None
        return ContentNormalizerService._quantize_non_negative(value)

    @staticmethod
    def _quantize_non_negative(value: Decimal) -> Decimal | None:
        max_funding = Decimal("9999999999999999.99")
        if not value.is_finite() or value < Decimal("0") or value > max_funding:
            return None
        try:
            return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return None

    def _resolve_currency_code(
        self,
        raw_currency: str | None,
        inline_currency: str | None,
        has_valid_amount: bool,
    ) -> str | None:
        if raw_currency is not None and raw_currency.strip():
            explicit = self._normalize_currency_token(
                raw_currency, allow_symbol=has_valid_amount
            )
            if explicit is None:
                return None
            if inline_currency is not None and explicit != inline_currency:
                return None
            return explicit
        return inline_currency

    @staticmethod
    def _normalize_currency_token(token: str, allow_symbol: bool) -> str | None:
        cleaned = unicodedata.normalize("NFKC", token).strip()
        if allow_symbol and cleaned in _SYMBOL_TO_ISO:
            return _SYMBOL_TO_ISO[cleaned]
        upper = cleaned.upper()
        if len(upper) == 3 and upper in _ISO_4217_CODES:
            return upper
        return None
