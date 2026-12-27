# [OMA-SCRAPING-T1] Versioned extraction contract for template-driven scraping

from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AnyUrl,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

MAX_TEXT_FIELD_LENGTH: int = 200_000

_SOURCE_URL_ADAPTER: TypeAdapter[AnyUrl] = TypeAdapter(AnyUrl)


def _validate_source_url(value: str) -> str:
    """Validate URI format while preserving the publisher-original string verbatim."""
    if any(ch.isspace() for ch in value):
        raise ValueError("source_url must be a valid URI without whitespace.")
    _SOURCE_URL_ADAPTER.validate_python(value)
    return value


BoundedText = Annotated[str, Field(max_length=MAX_TEXT_FIELD_LENGTH)]
SourceUrl = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_TEXT_FIELD_LENGTH,
        json_schema_extra={"format": "uri"},
    ),
    AfterValidator(_validate_source_url),
]


class RawOpportunityPayload(BaseModel):
    """Versioned raw payload contract consumed by the cleaning stage.

    Publisher-original values are preserved verbatim; no FK ids or
    canonical classifications are produced here.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0", "1.1"]
    title: BoundedText | None = None
    description: BoundedText | None = None
    provider_institution_name: BoundedText | None = None
    opportunity_type_raw: BoundedText | None = None
    eligibility_text: BoundedText | None = None
    application_url_candidate: BoundedText | None = None
    source_url: SourceUrl
    funding_amount_raw: BoundedText | None = None
    funding_currency_raw: BoundedText | None = None
    funding_description: BoundedText | None = None
    deadline_raw: BoundedText | None = None
    is_remote: bool | None = None
    eligible_countries: list[BoundedText] = Field(default_factory=list)
    study_locations: list[BoundedText] = Field(default_factory=list)
    education_levels: list[BoundedText] = Field(default_factory=list)
    majors: list[BoundedText] = Field(default_factory=list)
    special_statuses: list[BoundedText] = Field(default_factory=list)
    min_gpa_raw: BoundedText | None = None
    age_requirement_raw: BoundedText | None = None
    gender_requirement_raw: BoundedText | None = None
    country_scope_raw: BoundedText | None = None
    requires_completed_degree_raw: BoundedText | None = None
    experience_requirement_raw: BoundedText | None = None
    required_languages_raw: list[BoundedText] = Field(default_factory=list)
    required_tests_raw: list[BoundedText] = Field(default_factory=list)
    funding_type_raw: BoundedText | None = None
    benefits_raw: list[BoundedText] = Field(default_factory=list)


RAW_OPPORTUNITY_PAYLOAD_VERSION: str = "1.1"


class Level1FieldSpec(BaseModel):
    """Extraction specification for a single Level 1 (catalog) field."""

    model_config = ConfigDict(extra="forbid")

    selector: str
    extraction: Literal["text", "href", "src", "list"] = "text"
    required: bool = False
    multiple: bool = False


class Level1TemplateContract(BaseModel):
    """Contract for a Level 1 catalog template."""

    model_config = ConfigDict(extra="forbid")

    container_selector: str
    title: Level1FieldSpec
    detail_url: Level1FieldSpec
    summary: Level1FieldSpec | None = None
    image: Level1FieldSpec | None = None
    next_page: Level1FieldSpec | None = None


class Level2FieldSpec(BaseModel):
    """Extraction specification for a single Level 2 (detail) field."""

    model_config = ConfigDict(extra="forbid")

    selector: str
    extraction: Literal["text", "href", "src", "list"] = "text"
    required: bool = False
    multiple: bool = False


# Field names allowed in a Level 2 template must map to RawOpportunityPayload.
LEVEL2_ALLOWED_FIELDS: frozenset[str] = frozenset(
    RawOpportunityPayload.model_fields.keys()
) - {"schema_version"}


class Level2TemplateContract(BaseModel):
    """Contract for a Level 2 detail template."""

    model_config = ConfigDict(extra="forbid")

    fields: dict[str, Level2FieldSpec]

    @model_validator(mode="after")
    def _check_field_names(self) -> "Level2TemplateContract":
        unknown = set(self.fields) - LEVEL2_ALLOWED_FIELDS
        if unknown:
            raise ValueError(f"Unknown Level 2 fields: {sorted(unknown)}")
        return self

    def validate_field_names(self) -> None:
        unknown = set(self.fields) - LEVEL2_ALLOWED_FIELDS
        if unknown:
            raise ValueError(f"Unknown Level 2 fields: {sorted(unknown)}")
