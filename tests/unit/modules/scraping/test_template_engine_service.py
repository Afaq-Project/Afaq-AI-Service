# [OMA-W005-T028] [OMA-W005-T029] [OMA-W005-T032] [OMA-W008-T007] Unit tests for TemplateEngineService

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bs4 import BeautifulSoup
from prisma.models import ScrapingTemplate

from src.modules.infrastructure.llm.base import (
    StructuredCompletion,
    StructuredGenerator,
)
from src.modules.scraping.exceptions import ERR_EXTRACTION_FAILED
from src.modules.scraping.models import ExtractionResult
from src.modules.scraping.services.template_engine_service import (
    FieldMetrics,
    MicroRepairResponse,
    TemplateEngineService,
    parse_html,
)
from src.modules.scraping.services.template_engine_service.matcher import (
    evaluate_gate_2_coverage,
    evaluate_gate_3_text_bounds,
    extract_level_2_detail,
    extract_required_fields,
)
from src.modules.security.exceptions import (
    ERR_SELECTOR_SYNTAX_INVALID,
    SelectorSyntaxInvalidError,
)


# [OMA-W005-T028] Test 3-gate deterministic template matching without AI calls
def test_match_template_deterministic_3_gates():
    """Protects UC-03 & TEST-03: Verifies 3-gate deterministic evaluation matches template with 0 AI calls."""
    sample_html = """
    <html><body>
        <div class="card-container">
            <div class="opportunity-card">
                <h2 class="card-title">Erasmus Fellowship 2026</h2>
                <a class="card-link" href="/scholarships/erasmus-2026">View</a>
                <p class="card-snippet">Fully funded masters program in Europe.</p>
                <img class="card-image" src="https://example.edu/erasmus.jpg" />
            </div>
        </div>
    </body></html>
    """

    # Template 1: Gate 1 failure (container selector does not exist in DOM)
    t1_schema = {
        "schema_name": "t1_missing_container",
        "selectors": {
            "card_container": ".non-existent-table",
            "card_title": ".card-title",
            "card_link": ".card-link",
        },
    }
    t1 = ScrapingTemplate.model_construct(
        id="t1",
        level=1,
        version=1,
        hit_count=100,
        template_schema=t1_schema,
    )

    # Template 2: Gate 2 failure (container exists, but coverage < 80%)
    t2_schema = {
        "schema_name": "t2_low_coverage",
        "selectors": {
            "card_container": ".opportunity-card",
            "card_title": ".card-title",  # matches (1/5)
            "salary": ".salary-amount",  # missing
            "location": ".location-tag",  # missing
            "department": ".dept-name",  # missing
            "supervisor": ".prof-name",  # missing
        },
    }
    t2 = ScrapingTemplate.model_construct(
        id="t2",
        level=1,
        version=1,
        hit_count=80,
        template_schema=t2_schema,
    )

    # Template 3: Gate 3 failure (container exists, coverage >= 80%, but extracted text is whitespace)
    sample_html_empty_text = """
    <html><body>
        <div class="opportunity-card">
            <h2 class="card-title">   </h2>
        </div>
    </body></html>
    """
    t3_schema = {
        "schema_name": "t3_empty_text",
        "selectors": {
            "card_container": ".opportunity-card",
            "card_title": ".card-title",
        },
    }
    t3 = ScrapingTemplate.model_construct(
        id="t3",
        level=1,
        version=1,
        hit_count=50,
        template_schema=t3_schema,
    )

    # Template 4: Passes all 3 gates!
    t4_schema = {
        "schema_name": "t4_perfect_match",
        "selectors": {
            "card_container": ".opportunity-card",
            "card_title": ".card-title",
            "card_link": ".card-link",
            "card_snippet": ".card-snippet",
            "card_image": ".card-image",
        },
    }
    t4 = ScrapingTemplate.model_construct(
        id="t4",
        level=1,
        version=1,
        hit_count=20,
        template_schema=t4_schema,
    )

    mock_llm = MagicMock(spec=StructuredGenerator)
    engine = TemplateEngineService(llm_client=mock_llm)

    # Candidate list: t1 and t2 fail gates, t4 passes
    matched = engine.match_template_deterministic(sample_html, [t1, t2, t4])

    assert matched is not None
    assert matched.id == "t4"
    # Invariant: Zero AI invocations for deterministic hit
    mock_llm.generate.assert_not_called()

    # t3 fails Gate 3 (empty whitespace text)
    matched_t3 = engine.match_template_deterministic(sample_html_empty_text, [t3])
    assert matched_t3 is None


# [OMA-W005-T028] Test Level 1 catalog card extraction with discovered URLs
def test_extract_level_1_catalog():
    """Protects UC-01 & TEST-01: Extracts opportunity card records and discovered URLs for Level 1 catalog."""
    html = """
    <html><body>
        <div class="catalog-list">
            <div class="card">
                <a class="item-title" href="/grants/101">DAAD Scholarship 2026</a>
                <span class="desc">Monthly stipend for graduates.</span>
                <img class="thumb" src="/images/daad.png" />
            </div>
            <div class="card">
                <a class="item-title" href="/grants/102">Fulbright Fellowship</a>
                <span class="desc">Full tuition exchange.</span>
                <img class="thumb" src="/images/fulbright.png" />
            </div>
        </div>
    </body></html>
    """

    schema = {
        "schema_name": "catalog_v1",
        "selectors": {
            "card_container": ".card",
            "card_title": ".item-title",
            "card_link": ".item-title",
            "card_snippet": ".desc",
            "card_image": ".thumb",
        },
    }
    template = ScrapingTemplate.model_construct(
        id="tpl_catalog",
        level=1,
        version=1,
        template_schema=schema,
    )

    engine = TemplateEngineService()
    result = engine.extract_with_template(html, template)

    assert isinstance(result, ExtractionResult)
    assert result.level == 1
    assert result.success is True
    assert result.status == "success"
    assert len(result.discovered_urls) == 2
    assert "/grants/101" in result.discovered_urls
    assert "/grants/102" in result.discovered_urls

    cards = result.data.get("cards", [])
    assert len(cards) == 2
    assert cards[0]["card_title_preview"] == "DAAD Scholarship 2026"
    assert cards[0]["card_snippet_preview"] == "Monthly stipend for graduates."
    assert cards[0]["card_image_url"] == "/images/daad.png"


# [OMA-W005-T028] Test Level 2 detail scholarship extraction and field results telemetry
def test_extract_level_2_detail():
    """Protects UC-01 & TEST-01: Extracts structured educational and grant detail fields for Level 2."""
    html = """
    <html><body>
        <article class="grant-detail">
            <h1 class="scholarship-title">Chevening Masters Scholarship 2026</h1>
            <div class="host-uni">University of Oxford</div>
            <span class="coverage-type">Fully Funded</span>
            <span class="deadline-date">November 5, 2026</span>
            <a class="apply-btn" href="https://chevening.org/apply">Apply Now</a>
        </article>
    </body></html>
    """

    schema = {
        "schema_name": "detail_v1",
        "selectors": {
            "title": ".scholarship-title",
            "host_institution": ".host-uni",
            "financial_coverage": ".coverage-type",
            "deadline": ".deadline-date",
            "application_link": ".apply-btn",
            "missing_field": ".non-existent-box",
        },
    }
    template = ScrapingTemplate.model_construct(
        id="tpl_detail",
        level=2,
        version=1,
        template_schema=schema,
    )

    engine = TemplateEngineService()
    result = engine.extract_with_template(html, template)

    assert result.level == 2
    assert result.success is True
    assert result.data["title"] == "Chevening Masters Scholarship 2026"
    assert result.data["host_institution"] == "University of Oxford"
    assert result.data["financial_coverage"] == "Fully Funded"
    assert result.data["deadline"] == "November 5, 2026"
    assert result.data["application_link"] == "https://chevening.org/apply"

    # Field results telemetry tracking
    field_results = result.data.get("field_results", {})
    assert field_results["title"] is True
    assert field_results["deadline"] is True
    assert field_results["missing_field"] is False


def test_extract_level_2_detail_list_valued_fields():
    """Ensures all five list-valued contract fields return lists while scalar fields remain scalar."""
    html = """
    <html><body>
        <article class="grant-detail">
            <h1 class="scholarship-title">Global Merit Award</h1>
            <h1 class="scholarship-title">Duplicate Title Ignored</h1>
            <div class="host-uni">Imperial College London</div>
            <ul class="countries">
                <li>Egypt</li>
                <li>Jordan</li>
                <li>Egypt</li>
            </ul>
            <div class="locations">
                <span class="loc">United Kingdom</span>
                <span class="loc">Germany</span>
            </div>
            <ol class="levels">
                <li>Masters</li>
                <li>PhD</li>
            </ol>
            <span class="major">Computer Science</span>
            <span class="major">Data Science</span>
            <span class="status">Refugees</span>
            <span class="status">Women in STEM</span>
        </article>
    </body></html>
    """
    selectors = {
        "title": ".scholarship-title",
        "host_institution": ".host-uni",
        "eligible_countries": ".countries",
        "study_locations": ".loc",
        "education_levels": ".levels",
        "majors": ".major",
        "special_statuses": ".status",
    }
    template = ScrapingTemplate.model_construct(
        id="tpl_detail_lists",
        level=2,
        version=1,
        template_schema={"schema_name": "detail_v2", "selectors": selectors},
    )

    result = extract_level_2_detail(
        BeautifulSoup(html, "html.parser"), template, selectors
    )

    assert result.success is True
    assert result.data["title"] == "Global Merit Award"
    assert isinstance(result.data["title"], str)
    assert result.data["host_institution"] == "Imperial College London"
    assert isinstance(result.data["host_institution"], str)

    assert result.data["eligible_countries"] == ["Egypt", "Jordan"]
    assert result.data["study_locations"] == ["United Kingdom", "Germany"]
    assert result.data["education_levels"] == ["Masters", "PhD"]
    assert result.data["majors"] == ["Computer Science", "Data Science"]
    assert result.data["special_statuses"] == ["Refugees", "Women in STEM"]

    field_results = result.data["field_results"]
    for list_field in (
        "eligible_countries",
        "study_locations",
        "education_levels",
        "majors",
        "special_statuses",
    ):
        assert field_results[list_field] is True


# [OMA-W005-T028] Test extraction failure when HTML content is empty
def test_extract_with_template_empty_html():
    """Protects defensive boundary: Empty HTML returns failed ExtractionResult with ERR_EXTRACTION_FAILED."""
    schema = {"schema_name": "test", "selectors": {"title": "h1"}}
    template = ScrapingTemplate.model_construct(
        id="tpl_test", level=2, version=1, template_schema=schema
    )

    engine = TemplateEngineService()
    result = engine.extract_with_template("", template)

    assert result.success is False
    assert result.status == "failed"
    assert result.error_code == ERR_EXTRACTION_FAILED


# [OMA-W005-T029] Test rolling fill-rate metrics calculation and persistence
@pytest.mark.asyncio
async def test_update_field_metrics():
    """Protects UC-10: Updates rolling fill-rate metrics across consecutive extraction runs."""
    mock_repo = MagicMock()

    # Existing template in DB with 9 runs (8 successful for title, 9 for host)
    existing_template = ScrapingTemplate.model_construct(
        id="tpl_metrics",
        level=2,
        version=1,
        field_metrics={
            "title": {
                "field_name": "title",
                "total_runs": 9,
                "successful_runs": 8,
                "fill_rate": 0.8889,
                "baseline_fill_rate": 1.0,
            }
        },
    )
    mock_repo.get_template_by_id = AsyncMock(return_value=existing_template)
    mock_repo.update_field_metrics = AsyncMock()

    engine = TemplateEngineService(repository=mock_repo)

    # 10th run: title succeeded
    await engine.update_field_metrics(
        source_id="src_1",
        template_id="tpl_metrics",
        field_results={"title": True},
    )

    mock_repo.update_field_metrics.assert_awaited_once()
    call_args = mock_repo.update_field_metrics.call_args[0]
    updated_metrics = call_args[1]

    # After 10th run (9/10 successful): fill_rate = 0.9000
    assert updated_metrics["title"]["total_runs"] == 10
    assert updated_metrics["title"]["successful_runs"] == 9
    assert updated_metrics["title"]["fill_rate"] == 0.9


# [OMA-W005-T029] Test soft-drift detection flagging fields dropped > 40% below baseline
def test_detect_soft_drift():
    """Protects UC-10 & TEST-10: Detects soft-drift degradation where fill rate drops > 40% from baseline."""
    engine = TemplateEngineService()

    # Field 1: baseline 1.0, current fill_rate 0.55 -> drop 0.45 (> 0.40) -> FLAGGED
    # Field 2: baseline 1.0, current fill_rate 0.85 -> drop 0.15 (<= 0.40) -> NOT FLAGGED
    # Field 3: baseline 0.9, current fill_rate 0.40 -> drop 0.50 (> 0.40) -> FLAGGED
    metrics_list = [
        FieldMetrics(
            field_name="deadline",
            fill_rate=0.55,
            baseline_fill_rate=1.0,
            total_runs=20,
            successful_runs=11,
        ),
        FieldMetrics(
            field_name="title",
            fill_rate=0.85,
            baseline_fill_rate=1.0,
            total_runs=20,
            successful_runs=17,
        ),
        FieldMetrics(
            field_name="host_institution",
            fill_rate=0.40,
            baseline_fill_rate=0.90,
            total_runs=20,
            successful_runs=8,
        ),
    ]

    flagged = engine.detect_soft_drift(metrics_list)

    assert "deadline" in flagged
    assert "host_institution" in flagged
    assert "title" not in flagged


# [OMA-W005-T032] Test minimal DOM snippet extraction and minor version increment helper
def test_dom_snippet_and_version_increment():
    """Protects UC-10: Verifies token-efficient DOM snippet extraction and semver minor increments."""
    html = """
    <html><body>
        <div class="main-content">
            <header><h1>University Header</h1></header>
            <div class="application-deadline" id="app_deadline">
                <span>Closing: December 31, 2026</span>
            </div>
            <footer>Contact</footer>
        </div>
    </body></html>
    """

    snippet = TemplateEngineService._extract_dom_snippet(
        html, "application_deadline", max_chars=500
    )
    assert "Closing: December 31, 2026" in snippet
    assert len(snippet) <= 500

    # Minor version increments (v1.0 -> v1.1, v1.9 -> v1.10, 1 -> v1.1)
    assert TemplateEngineService._increment_minor_version("v1.0") == "v1.1"
    assert TemplateEngineService._increment_minor_version("v1.9") == "v1.10"
    assert TemplateEngineService._increment_minor_version("1") == "v1.1"
    assert TemplateEngineService._increment_minor_version("v2.3") == "v2.4"


# [OMA-W005-T032] Test 4-stage validation pipeline on synthesized micro-repair selector
@pytest.mark.asyncio
async def test_validate_synthesized_selector_pipeline():
    """Protects UC-10 & Section 3.3: Verifies 4-stage validation pipeline rejects invalid, bloated, or unsafe selectors."""
    valid_schema = {
        "schema_name": "detail_test",
        "selectors": {"title": "h1.title", "deadline": "span.date"},
    }
    sample_html = "<html><body><h1 class='title'>Test</h1><span class='date'>Tomorrow</span></body></html>"

    # Stage 1a: Empty selector rejected
    with pytest.raises(SelectorSyntaxInvalidError) as exc_info:
        await TemplateEngineService._validate_synthesized_selector(
            replacement_selector="",
            degraded_field="deadline",
            candidate_schema=valid_schema,
            html=sample_html,
        )
    assert exc_info.value.error_code == ERR_SELECTOR_SYNTAX_INVALID

    # Stage 1b: Bloated selector (> 300 chars) rejected
    bloated_sel = "div > " * 60 + "span"
    with pytest.raises(SelectorSyntaxInvalidError) as exc_info2:
        await TemplateEngineService._validate_synthesized_selector(
            replacement_selector=bloated_sel,
            degraded_field="deadline",
            candidate_schema=valid_schema,
            html=sample_html,
        )
    assert exc_info2.value.error_code == ERR_SELECTOR_SYNTAX_INVALID

    # Stage 1c: Malformed CSS syntax rejected
    with pytest.raises(SelectorSyntaxInvalidError) as exc_info3:
        await TemplateEngineService._validate_synthesized_selector(
            replacement_selector="div[unclosed-attribute",
            degraded_field="deadline",
            candidate_schema=valid_schema,
            html=sample_html,
        )
    assert exc_info3.value.error_code == ERR_SELECTOR_SYNTAX_INVALID

    # Valid, clean selector passes all 4 stages without error
    await TemplateEngineService._validate_synthesized_selector(
        replacement_selector="span.date",
        degraded_field="deadline",
        candidate_schema=valid_schema,
        html=sample_html,
    )


# [OMA-W005-T032] Test targeted micro-repair ensuring other selectors remain immutable
@pytest.mark.asyncio
async def test_micro_repair_field_immutability_and_versioning():
    """Protects UC-10 & TEST-10: Micro-repair updates ONLY degraded selector; others remain strictly immutable."""
    html_sample = """
    <html><body>
        <h1 class="post-title">Oxford Rhodes Scholarship</h1>
        <div class="info-box">
            <span class="closing-deadline">October 15, 2026</span>
        </div>
        <p class="summary-body">Prestigious postgraduate award.</p>
    </body></html>
    """

    initial_schema = {
        "schema_name": "rhodes_template",
        "version": "v1.0",
        "selectors": {
            "title": ".post-title",
            "body": ".summary-body",
            "deadline": ".old-dead-selector",  # degraded field
        },
    }

    template = ScrapingTemplate.model_construct(
        id="tpl_rhodes",
        level=2,
        version=1,
        template_schema=initial_schema,
    )

    # Mock structured LLM completion returning replacement selector for deadline
    mock_llm_response = MicroRepairResponse(
        field_name="deadline",
        replacement_selector=".closing-deadline",
        explanation="Updated selector to target .closing-deadline inside .info-box",
    )
    mock_completion = StructuredCompletion(
        output=mock_llm_response,
        model="gemini-2.5-flash",
        input_tokens=150,
        output_tokens=30,
        latency_ms=250,
    )

    mock_llm = MagicMock(spec=StructuredGenerator)
    mock_llm.generate = AsyncMock(return_value=mock_completion)

    async def mock_update_template(t_id, template_schema):
        return ScrapingTemplate.model_construct(
            id=t_id, level=2, version=1, template_schema=template_schema
        )

    mock_repo = MagicMock()
    mock_repo._db = None
    mock_repo.get_template_by_id = AsyncMock(return_value=template)
    mock_repo.update_template = AsyncMock(side_effect=mock_update_template)

    engine = TemplateEngineService(repository=mock_repo, llm_client=mock_llm)

    repaired_template = await engine.micro_repair_field(
        html=html_sample,
        template=template,
        degraded_field="deadline",
    )

    repaired_schema = repaired_template.template_schema
    if hasattr(repaired_schema, "data"):
        repaired_schema = repaired_schema.data

    # Invariant: ONLY 'deadline' selector was modified
    assert repaired_schema["selectors"]["deadline"] == ".closing-deadline"

    # Invariant: Other selectors remain strictly immutable!
    assert repaired_schema["selectors"]["title"] == ".post-title"
    assert repaired_schema["selectors"]["body"] == ".summary-body"

    # Invariant: Minor version incremented (v1.0 -> v1.1)
    assert repaired_schema["version"] == "v1.1"


# [OMA-W008-T007] Test Gate 3 text bounds check: < 3 chars or non-printable content fails Gate 3, substantive passes
def test_gate_3_text_bounds_check():
    """Protects UC-03 & FR-012: Verifies Gate 3 text bounds rejects text < 3 chars or non-printable, while accepting substantive text."""
    # 1. Direct function boundaries verification
    # Empty list fails
    assert evaluate_gate_3_text_bounds([]) is False

    # Text < 3 characters fails
    assert evaluate_gate_3_text_bounds([""]) is False
    assert evaluate_gate_3_text_bounds(["a"]) is False
    assert evaluate_gate_3_text_bounds(["12"]) is False
    assert evaluate_gate_3_text_bounds(["  ok  "]) is False  # stripped length is 2 < 3
    assert evaluate_gate_3_text_bounds(["   "]) is False

    # Non-printable content (< 80% printable characters) fails
    assert evaluate_gate_3_text_bounds(["\x00\x01\x02\x03\x04\x05\x06bad"]) is False
    assert evaluate_gate_3_text_bounds(["\x00\x00\x00test"]) is False

    # Text exceeding 500k characters fails
    assert evaluate_gate_3_text_bounds(["a" * 500_001]) is False

    # Substantive printable text passes
    assert (
        evaluate_gate_3_text_bounds(["abc"]) is True
    )  # boundary: exactly 3 printable chars
    assert evaluate_gate_3_text_bounds(["Fully Funded Masters 2026"]) is True
    assert (
        evaluate_gate_3_text_bounds(
            ["Scholarship Title", "Oxford University", "https://oxford.edu"]
        )
        is True
    )

    # 2. End-to-end integration through TemplateEngineService.match_template_deterministic
    engine = TemplateEngineService()
    template_schema = {
        "schema_name": "gate3_test_schema",
        "selectors": {
            "card_container": ".opportunity-card",
            "card_title": ".card-title",
        },
    }
    template = ScrapingTemplate.model_construct(
        id="t_gate3",
        level=1,
        version=1,
        hit_count=50,
        template_schema=template_schema,
    )

    # DOM with text < 3 characters: fails Gate 3
    html_short_text = """
    <html><body>
        <div class="opportunity-card">
            <h2 class="card-title">hi</h2>
        </div>
    </body></html>
    """
    assert engine.match_template_deterministic(html_short_text, [template]) is None

    # DOM with non-printable content: fails Gate 3
    html_non_printable = """
    <html><body>
        <div class="opportunity-card">
            <h2 class="card-title">\x00\x01\x02\x03\x04\x05\x06broken</h2>
        </div>
    </body></html>
    """
    assert engine.match_template_deterministic(html_non_printable, [template]) is None

    # DOM with substantive text: passes Gate 3
    html_substantive = """
    <html><body>
        <div class="opportunity-card">
            <h2 class="card-title">Erasmus Mundus Scholarship 2026</h2>
        </div>
    </body></html>
    """
    matched = engine.match_template_deterministic(html_substantive, [template])
    assert matched is not None
    assert matched.id == "t_gate3"


def test_parse_html_and_soup_reuse_avoids_reparse():
    """Verifies parse_html and passing soup= reuses parsed DOM across match and extract."""
    html = """
    <html><body>
        <article class="grant-detail">
            <h1 class="title">Horizon Europe Grant</h1>
            <div class="content">Funding for international researchers.</div>
        </article>
    </body></html>
    """
    soup = parse_html(html)
    assert isinstance(soup, BeautifulSoup)

    template = ScrapingTemplate.model_construct(
        id="tpl_soup_reuse",
        level=2,
        version=1,
        hit_count=10,
        template_schema={
            "schema_name": "detail_l2",
            "selectors": {"title": ".title", "content": ".content"},
        },
    )
    engine = TemplateEngineService()

    with patch(
        "src.modules.scraping.services.template_engine_service.matcher.parse_html"
    ) as spy_parse:
        matched = engine.match_template_deterministic(html, [template], soup=soup)
        extracted = engine.extract_with_template(html, template, soup=soup)

    spy_parse.assert_not_called()
    assert matched is template
    assert extracted.success is True
    assert extracted.data["title"] == "Horizon Europe Grant"
    assert extracted.data["content"] == "Funding for international researchers."


@pytest.mark.asyncio
async def test_template_cache_hit_and_invalidation_on_create_template(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verifies TTL cache hit avoids repeated DB loads and invalidates after create_template."""
    now_mono = 100.0
    monkeypatch.setattr(
        "src.modules.scraping.services.template_engine_service.time.monotonic",
        lambda: now_mono,
    )

    html = (
        "<html><body><article><h1>Global Fellowship</h1>"
        "<p class='body'>Full tuition and stipend support.</p></article></body></html>"
    )
    soup = parse_html(html)
    schema_candidate = {
        "schema_name": "detail_l2",
        "selectors": {"title": "h1", "content": ".body"},
    }
    created_tpl = ScrapingTemplate.model_construct(
        id="tpl_created",
        source_id="src-cache",
        level=2,
        version=1,
        hit_count=1,
        template_schema=schema_candidate,
    )

    mock_repo = MagicMock()
    mock_repo.get_templates_for_source = AsyncMock(side_effect=[[], [created_tpl]])
    mock_repo.create_template = AsyncMock(return_value=created_tpl)

    engine = TemplateEngineService(
        repository=mock_repo, template_cache_ttl_seconds=60.0
    )

    # Call 1: cache miss -> DB returns [] -> schema validated & persisted -> cache invalidated
    res1 = await engine.get_or_synthesize_template(
        source_id="src-cache",
        level=2,
        html=html,
        layout_signature="sig-1",
        schema_candidate=schema_candidate,
        soup=soup,
    )
    assert res1 is created_tpl
    mock_repo.create_template.assert_awaited_once()
    assert mock_repo.get_templates_for_source.await_count == 1

    # Call 2: cache was invalidated by create_template -> re-queries DB and populates cache
    res2 = await engine.get_or_synthesize_template(
        source_id="src-cache",
        level=2,
        html=html,
        layout_signature="sig-1",
        soup=soup,
    )
    assert res2 is created_tpl
    assert mock_repo.get_templates_for_source.await_count == 2

    # Call 3: within TTL -> served from cache without DB query
    now_mono = 120.0
    res3 = await engine.get_or_synthesize_template(
        source_id="src-cache",
        level=2,
        html=html,
        layout_signature="sig-1",
        soup=soup,
    )
    assert res3 is created_tpl
    assert mock_repo.get_templates_for_source.await_count == 2


def test_evaluate_gate_2_coverage_required_vs_legacy_fields():
    """Gate 2 scores only required fields when flagged and preserves legacy all-field scoring."""
    html = """
    <html><body>
        <article>
            <h1 class="title">DAAD Research Grant</h1>
            <div class="desc">Full research funding for doctoral candidates.</div>
            <span class="opt-gpa">3.5</span>
            <span class="opt-short">M</span>
        </article>
    </body></html>
    """
    soup = parse_html(html)

    # 1. Required fields succeed while optional fields are missing -> Gate 2 passes.
    schema_with_optional_missing = {
        "schema_name": "detail_v1_1",
        "fields": {
            "title": {"selector": ".title", "required": True},
            "description": {"selector": ".desc", "required": True},
            "min_gpa_raw": {"selector": ".missing-gpa", "required": False},
            "benefits_raw": {"selector": ".missing-benefits", "required": False},
            "required_tests_raw": {"selector": ".missing-tests", "required": False},
        },
    }
    required = extract_required_fields(schema_with_optional_missing)
    assert required == {"title", "description"}

    selectors = {
        k: v["selector"] for k, v in schema_with_optional_missing["fields"].items()
    }
    passed, texts = evaluate_gate_2_coverage(soup, selectors, required_fields=required)
    assert passed is True
    assert texts == [
        "DAAD Research Grant",
        "Full research funding for doctoral candidates.",
    ]

    tpl_pass = ScrapingTemplate.model_construct(
        id="tpl_req_pass",
        level=2,
        version=1,
        hit_count=10,
        template_schema=schema_with_optional_missing,
    )
    engine = TemplateEngineService()
    assert engine.match_template_deterministic(html, [tpl_pass], soup=soup) is tpl_pass

    # 2. Required field missing fails even when optional fields extract cleanly.
    schema_with_required_missing = {
        "schema_name": "detail_v1_1_fail",
        "fields": {
            "title": {"selector": ".title", "required": True},
            "description": {"selector": ".missing-desc", "required": True},
            "min_gpa_raw": {"selector": ".opt-gpa", "required": False},
            "gender_requirement_raw": {"selector": ".opt-short", "required": False},
        },
    }
    req_fail = extract_required_fields(schema_with_required_missing)
    assert req_fail == {"title", "description"}
    selectors_fail = {
        k: v["selector"] for k, v in schema_with_required_missing["fields"].items()
    }
    passed_fail, _ = evaluate_gate_2_coverage(
        soup, selectors_fail, required_fields=req_fail
    )
    assert passed_fail is False

    tpl_fail = ScrapingTemplate.model_construct(
        id="tpl_req_fail",
        level=2,
        version=1,
        hit_count=10,
        template_schema=schema_with_required_missing,
    )
    assert engine.match_template_deterministic(html, [tpl_fail], soup=soup) is None

    # 3. Short optional field value does not break Gate 3 when only required fields are evaluated.
    schema_short_optional = {
        "schema_name": "detail_short_opt",
        "fields": {
            "title": {"selector": ".title", "required": True},
            "description": {"selector": ".desc", "required": True},
            "gender_requirement_raw": {"selector": ".opt-short", "required": False},
        },
    }
    tpl_short_opt = ScrapingTemplate.model_construct(
        id="tpl_short_opt",
        level=2,
        version=1,
        hit_count=10,
        template_schema=schema_short_optional,
    )
    assert (
        engine.match_template_deterministic(html, [tpl_short_opt], soup=soup)
        is tpl_short_opt
    )

    # 4. Legacy schema with no `required` flags evaluates all non-container fields.
    legacy_schema = {
        "schema_name": "legacy_detail",
        "selectors": {
            "title": ".title",
            "description": ".desc",
            "min_gpa_raw": ".missing-gpa",
            "benefits_raw": ".missing-benefits",
        },
    }
    assert extract_required_fields(legacy_schema) is None
    legacy_passed, _ = evaluate_gate_2_coverage(soup, legacy_schema["selectors"])
    assert legacy_passed is False

    tpl_legacy = ScrapingTemplate.model_construct(
        id="tpl_legacy",
        level=2,
        version=1,
        hit_count=10,
        template_schema=legacy_schema,
    )
    assert engine.match_template_deterministic(html, [tpl_legacy], soup=soup) is None


def test_extract_level_2_detail_v1_1_list_fields_and_app_url_candidate():
    """New v1.1 list fields extract lists and application_url_candidate extracts href."""
    html = """
    <html><body>
        <article>
            <h1>Merit Fellowship</h1>
            <a class="apply" href="https://apply.example.edu/merit">Apply Now</a>
            <span class="gpa">3.2 / 4.0</span>
            <ul class="langs"><li>English</li><li>Arabic</li></ul>
            <ul class="tests"><li>IELTS 6.5</li><li>GRE 315</li></ul>
            <ul class="benefits"><li>Full Tuition</li><li>Monthly Stipend</li></ul>
        </article>
    </body></html>
    """
    selectors = {
        "title": "h1",
        "application_url_candidate": "a.apply",
        "min_gpa_raw": ".gpa",
        "required_languages_raw": ".langs",
        "required_tests_raw": ".tests",
        "benefits_raw": ".benefits",
    }
    template = ScrapingTemplate.model_construct(
        id="tpl_v1_1",
        level=2,
        version=1,
        template_schema={"schema_name": "detail_v1_1", "selectors": selectors},
    )
    result = extract_level_2_detail(parse_html(html), template, selectors)
    assert result.data["application_url_candidate"] == "https://apply.example.edu/merit"
    assert result.data["min_gpa_raw"] == "3.2 / 4.0"
    assert result.data["required_languages_raw"] == ["English", "Arabic"]
    assert result.data["required_tests_raw"] == ["IELTS 6.5", "GRE 315"]
    assert result.data["benefits_raw"] == ["Full Tuition", "Monthly Stipend"]
