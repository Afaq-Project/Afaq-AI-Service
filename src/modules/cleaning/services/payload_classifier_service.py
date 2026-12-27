"""Phase 2 payload validation, contract enforcement, and input classification."""

from __future__ import annotations

import json
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.modules.cleaning.exceptions import (
    ERR_CLEANING_CONTRACT_VERSION_MISSING,
    ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED,
    ERR_CLEANING_CORE_CONTENT_INVALID,
    ERR_CLEANING_MISSING_SOURCE_URL,
    ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED,
    ERR_CLEANING_PAYLOAD_INVALID_JSON,
    ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED,
    ERR_CLEANING_TYPE_MISMATCH,
    ERR_CLEANING_UNKNOWN_FIELDS,
)
from src.modules.cleaning.models import (
    ApplicationUrlDecision,
    FieldDiagnostic,
    InputClassification,
    Phase2Assessment,
    RawRecordMetadata,
)

_SUPPORTED_SCHEMA_VERSIONS = frozenset({"1.0", "1.1"})
_MIN_CORE_TEXT_LENGTH = 3
_DEFAULT_MAX_PAYLOAD_BYTES = 5_242_880
_DEFAULT_MAX_JSON_DEPTH = 10
_DEFAULT_MAX_TEXT_LENGTH = 200_000
_DEFAULT_MAX_LIST_ITEMS = 500

_TYPE_ERROR_CODES = frozenset(
    {
        "string_type",
        "bool_type",
        "list_type",
        "int_type",
        "float_type",
        "dict_type",
        "literal_error",
    }
)

StrictLimitedStr = str


class _RawOpportunityPayloadBase(BaseModel):
    """Shared strict fields across raw opportunity payload contract versions."""

    model_config = ConfigDict(extra="forbid", strict=True)

    title: StrictLimitedStr | None = None
    description: StrictLimitedStr | None = None
    provider_institution_name: StrictLimitedStr | None = None
    opportunity_type_raw: StrictLimitedStr | None = None
    eligibility_text: StrictLimitedStr | None = None
    application_url_candidate: StrictLimitedStr | None = None
    source_url: StrictLimitedStr
    funding_amount_raw: StrictLimitedStr | None = None
    funding_currency_raw: StrictLimitedStr | None = None
    funding_description: StrictLimitedStr | None = None
    deadline_raw: StrictLimitedStr | None = None
    is_remote: bool | None = None
    eligible_countries: list[StrictLimitedStr] = Field(
        default_factory=list, max_length=_DEFAULT_MAX_LIST_ITEMS
    )
    study_locations: list[StrictLimitedStr] = Field(
        default_factory=list, max_length=_DEFAULT_MAX_LIST_ITEMS
    )
    education_levels: list[StrictLimitedStr] = Field(
        default_factory=list, max_length=_DEFAULT_MAX_LIST_ITEMS
    )
    majors: list[StrictLimitedStr] = Field(
        default_factory=list, max_length=_DEFAULT_MAX_LIST_ITEMS
    )
    special_statuses: list[StrictLimitedStr] = Field(
        default_factory=list, max_length=_DEFAULT_MAX_LIST_ITEMS
    )


class RawOpportunityPayloadV1(_RawOpportunityPayloadBase):
    """Strict Pydantic v2 contract matching raw_opportunity_payload_v1.0.schema.json."""

    schema_version: Literal["1.0"]


class RawOpportunityPayloadV1_1(_RawOpportunityPayloadBase):
    """Strict Pydantic v2 contract matching extraction_contract.py v1.1."""

    schema_version: Literal["1.1"]
    min_gpa_raw: StrictLimitedStr | None = None
    age_requirement_raw: StrictLimitedStr | None = None
    gender_requirement_raw: StrictLimitedStr | None = None
    country_scope_raw: StrictLimitedStr | None = None
    requires_completed_degree_raw: StrictLimitedStr | None = None
    experience_requirement_raw: StrictLimitedStr | None = None
    required_languages_raw: list[StrictLimitedStr] = Field(
        default_factory=list, max_length=_DEFAULT_MAX_LIST_ITEMS
    )
    required_tests_raw: list[StrictLimitedStr] = Field(
        default_factory=list, max_length=_DEFAULT_MAX_LIST_ITEMS
    )
    funding_type_raw: StrictLimitedStr | None = None
    benefits_raw: list[StrictLimitedStr] = Field(
        default_factory=list, max_length=_DEFAULT_MAX_LIST_ITEMS
    )


class PayloadClassifierService:
    """Pure in-memory Phase 2 validator and classifier for raw opportunity payloads."""

    def __init__(
        self,
        max_payload_bytes: int = _DEFAULT_MAX_PAYLOAD_BYTES,
        max_json_depth: int = _DEFAULT_MAX_JSON_DEPTH,
        max_text_length: int = _DEFAULT_MAX_TEXT_LENGTH,
    ) -> None:
        self._max_payload_bytes = max_payload_bytes
        self._max_json_depth = max_json_depth
        self._max_text_length = max_text_length

    def classify_and_map(
        self,
        raw_payload: dict[str, Any] | str | None,
        metadata: RawRecordMetadata,
    ) -> Phase2Assessment:
        """Validate raw_payload against v1.0 or v1.1 contract and classify completeness."""
        payload_dict, error = self._parse_and_check_limits(raw_payload)
        if error is not None or payload_dict is None:
            return self._invalid_assessment(
                metadata=metadata,
                error_code=error or ERR_CLEANING_PAYLOAD_INVALID_JSON,
                field_name="raw_payload",
                message="Raw payload failed JSON or size/depth limits",
            )

        version_error = self._check_schema_version(payload_dict)
        if version_error is not None:
            return self._invalid_assessment(
                metadata=metadata,
                error_code=version_error,
                field_name="schema_version",
                message="Payload schema_version is missing or unsupported",
            )

        schema_version = payload_dict["schema_version"]
        validated, contract_error = self._validate_contract(
            payload_dict, schema_version
        )
        if contract_error is not None or validated is None:
            return self._invalid_assessment(
                metadata=metadata,
                error_code=contract_error or ERR_CLEANING_PAYLOAD_INVALID_JSON,
                field_name="raw_payload",
                message=f"Payload failed strict v{schema_version} contract validation",
            )

        return self._classify_validated(validated, metadata)

    def _parse_and_check_limits(
        self,
        raw_payload: dict[str, Any] | str | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        if raw_payload is None:
            return None, ERR_CLEANING_PAYLOAD_INVALID_JSON

        if isinstance(raw_payload, dict):
            if self._measure_json_depth(raw_payload) > self._max_json_depth:
                return None, ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED
            return self._coerce_dict_to_dict(raw_payload)

        if not isinstance(raw_payload, str):
            return None, ERR_CLEANING_PAYLOAD_INVALID_JSON

        payload_dict, parse_err = self._coerce_str_to_dict(raw_payload)
        if parse_err is not None or payload_dict is None:
            return None, parse_err

        if self._measure_json_depth(payload_dict) > self._max_json_depth:
            return None, ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED

        return payload_dict, None

    def _coerce_str_to_dict(
        self,
        raw_payload: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        if len(raw_payload.encode("utf-8")) > self._max_payload_bytes:
            return None, ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED
        if self._estimate_json_string_depth(raw_payload) > self._max_json_depth:
            return None, ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED
        try:
            loaded = json.loads(raw_payload)
        except RecursionError:
            return None, ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED
        except json.JSONDecodeError:
            return None, ERR_CLEANING_PAYLOAD_INVALID_JSON
        if not isinstance(loaded, dict):
            return None, ERR_CLEANING_PAYLOAD_INVALID_JSON
        return loaded, None

    def _coerce_dict_to_dict(
        self,
        raw_payload: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str | None]:
        try:
            serialized = json.dumps(raw_payload, ensure_ascii=False)
        except RecursionError:
            return None, ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED
        except (TypeError, ValueError):
            return None, ERR_CLEANING_PAYLOAD_INVALID_JSON
        if len(serialized.encode("utf-8")) > self._max_payload_bytes:
            return None, ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED
        return dict(raw_payload), None

    @staticmethod
    def _estimate_json_string_depth(raw_json: str) -> int:
        """Estimate max bracket/brace nesting depth in a JSON string iteratively."""
        depth = 0
        max_depth = 0
        in_string = False
        escaped = False
        for ch in raw_json:
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_string:
                escaped = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch in "{[":
                depth += 1
                if depth > max_depth:
                    max_depth = depth
            elif ch in "}]":
                depth = max(0, depth - 1)
        return max_depth

    @staticmethod
    def _iter_container_children(node: Any) -> list[Any]:
        """Return immediate dict/list children of a JSON container node."""
        if isinstance(node, dict):
            return [child for child in node.values() if isinstance(child, (dict, list))]
        if isinstance(node, list):
            return [child for child in node if isinstance(child, (dict, list))]
        return []

    @staticmethod
    def _measure_json_depth(root: dict[str, Any]) -> int:
        """Compute maximum nesting depth iteratively to avoid recursion limits."""
        max_depth = 0
        stack: list[tuple[Any, int]] = [(root, 1)]
        while stack:
            node, depth = stack.pop()
            if depth > max_depth:
                max_depth = depth
            for child in PayloadClassifierService._iter_container_children(node):
                stack.append((child, depth + 1))
        return max_depth

    @staticmethod
    def _check_schema_version(payload_dict: dict[str, Any]) -> str | None:
        if "schema_version" not in payload_dict:
            return ERR_CLEANING_CONTRACT_VERSION_MISSING
        version = payload_dict.get("schema_version")
        if not isinstance(version, str) or version not in _SUPPORTED_SCHEMA_VERSIONS:
            return ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED
        return None

    def _validate_contract(
        self,
        payload_dict: dict[str, Any],
        schema_version: str,
    ) -> tuple[_RawOpportunityPayloadBase | None, str | None]:
        contract_cls: type[_RawOpportunityPayloadBase] = (
            RawOpportunityPayloadV1_1
            if schema_version == "1.1"
            else RawOpportunityPayloadV1
        )
        try:
            validated = contract_cls.model_validate(payload_dict)
        except ValidationError as exc:
            return None, self._map_validation_error(exc)

        if self._exceeds_text_limit(validated):
            return None, ERR_CLEANING_PAYLOAD_INVALID_JSON

        return validated, None

    def _exceeds_text_limit(self, validated: _RawOpportunityPayloadBase) -> bool:
        limit = self._max_text_length
        for value in validated.model_dump().values():
            if isinstance(value, str) and len(value) > limit:
                return True
            if isinstance(value, list) and any(
                isinstance(item, str) and len(item) > limit for item in value
            ):
                return True
        return False

    @staticmethod
    def _map_validation_error(exc: ValidationError) -> str:
        errors = exc.errors()
        for err in errors:
            if err.get("type") == "extra_forbidden":
                return ERR_CLEANING_UNKNOWN_FIELDS
        for err in errors:
            if err.get("loc") == ("source_url",) and err.get("type") in {
                "missing",
                "string_too_short",
            }:
                return ERR_CLEANING_MISSING_SOURCE_URL
        for err in errors:
            if err.get("type") in _TYPE_ERROR_CODES:
                return ERR_CLEANING_TYPE_MISMATCH
        return ERR_CLEANING_PAYLOAD_INVALID_JSON

    def _classify_validated(
        self,
        validated: _RawOpportunityPayloadBase,
        metadata: RawRecordMetadata,
    ) -> Phase2Assessment:
        if not self._has_min_text(validated.description):
            return self._invalid_assessment(
                metadata=metadata,
                error_code=ERR_CLEANING_CORE_CONTENT_INVALID,
                field_name="description",
                message="Core content (description) is missing or too short",
            )

        if not self._is_valid_http_url(validated.source_url):
            return self._invalid_assessment(
                metadata=metadata,
                error_code=ERR_CLEANING_MISSING_SOURCE_URL,
                field_name="source_url",
                message="Canonical source_url is blank or has an invalid HTTP(S) URL",
            )

        missing_fields: list[str] = []
        diagnostics: list[FieldDiagnostic] = []

        if not self._has_min_text(validated.title):
            missing_fields.append("title")
            diagnostics.append(
                FieldDiagnostic(
                    field_name="title",
                    status="missing",
                    message="Title is missing or <= 2 characters after trimming",
                )
            )

        if not self._has_min_text(validated.provider_institution_name):
            missing_fields.append("provider_institution_name")
            diagnostics.append(
                FieldDiagnostic(
                    field_name="provider_institution_name",
                    status="missing",
                    message="Provider institution name is missing or too short after trimming",
                )
            )

        app_url_decision = self._resolve_application_url(metadata)
        if not app_url_decision.is_valid:
            missing_fields.append("application_url")
            diagnostics.append(
                FieldDiagnostic(
                    field_name="application_url",
                    status="missing",
                    message=app_url_decision.reason
                    or "Verified final_application_url is unavailable",
                )
            )

        classification = (
            InputClassification.INCOMPLETE
            if missing_fields
            else InputClassification.COMPLETE
        )

        return Phase2Assessment(
            classification=classification,
            missing_fields=missing_fields,
            error_code=None,
            diagnostics=diagnostics,
            metadata=metadata,
            parsed_payload=validated.model_dump(),
            application_url_decision=app_url_decision,
        )

    @staticmethod
    def _has_min_text(value: str | None) -> bool:
        return value is not None and len(value.strip()) >= _MIN_CORE_TEXT_LENGTH

    @staticmethod
    def _is_valid_http_url(value: str | None) -> bool:
        if not value or not value.strip():
            return False
        try:
            parsed = urlsplit(value.strip())
        except ValueError:
            return False
        return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)

    @classmethod
    def _resolve_application_url(
        cls,
        metadata: RawRecordMetadata,
    ) -> ApplicationUrlDecision:
        if metadata.link_verification_status == "valid" and cls._is_valid_http_url(
            metadata.final_application_url
        ):
            assert metadata.final_application_url is not None
            return ApplicationUrlDecision(
                application_url=metadata.final_application_url.strip(),
                is_valid=True,
                reason="Verified final_application_url accepted",
            )
        return ApplicationUrlDecision(
            application_url=None,
            is_valid=False,
            reason=(
                "final_application_url requires link_verification_status == 'valid' "
                "and a valid HTTP(S) URL"
            ),
        )

    @staticmethod
    def _invalid_assessment(
        metadata: RawRecordMetadata,
        error_code: str,
        field_name: str,
        message: str,
    ) -> Phase2Assessment:
        return Phase2Assessment(
            classification=InputClassification.INVALID,
            missing_fields=[],
            error_code=error_code,
            diagnostics=[
                FieldDiagnostic(
                    field_name=field_name,
                    status="invalid",
                    message=message,
                    error_code=error_code,
                )
            ],
            metadata=metadata,
            parsed_payload=None,
            application_url_decision=None,
        )
