"""Idempotent local test database setup and fixture seeder for Feature 3.

Safety guarantee (fail-closed, matching scripts/seed_test_db.py):
- Refuses to connect unless DATABASE_URL is explicitly set, resolves to
  localhost / 127.0.0.1 / ::1, and targets a database ending with '_test'.
- If DIRECT_URL is set, it must also satisfy the same checks and point to the
  exact same local test database target.
- Never logs credentials or full connection URLs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import asyncpg

SETUP_SQL_PATH = Path(__file__).with_name("setup_local_cleaning_test_db.sql")

# Deterministic UUIDs distinct from scripts/seed_test_db.py fixtures
SOURCE_EN_ID = "c3100000-0000-4000-8000-000000000001"
SOURCE_AR_ID = "c3100000-0000-4000-8000-000000000002"

OP_MISSED_COMPLETED_ID = "c3200000-0000-4000-8000-000000000001"
OP_MISSED_PARTIAL_ID = "c3200000-0000-4000-8000-000000000002"
OP_ACTIVE_LEASE_ID = "c3200000-0000-4000-8000-000000000003"
OP_EXPIRED_LEASE_ID = "c3200000-0000-4000-8000-000000000004"

ACTIVE_CLAIM_TOKEN = "c3f00000-0000-4000-8000-000000000031"
EXPIRED_CLAIM_TOKEN = "c3f00000-0000-4000-8000-000000000041"


class SeedConfigurationError(ValueError):
    """Raised when the seeder cannot prove it targets a local *_test database."""


def _test_database_target(
    database_url: str, variable_name: str
) -> tuple[str, int, str]:
    """Return a local test database target; reject remote and ambiguous URLs."""
    try:
        parsed = urlsplit(database_url)
        database_name = unquote(parsed.path.removeprefix("/"))
        host = parsed.hostname
        port = parsed.port or 5432
    except ValueError as exc:
        raise SeedConfigurationError(
            f"{variable_name} is not a valid PostgreSQL connection URL."
        ) from exc

    if parsed.scheme not in {"postgres", "postgresql"} or not host:
        raise SeedConfigurationError(
            f"{variable_name} must be a PostgreSQL URL with an explicit host."
        )
    if host.lower() not in {"localhost", "127.0.0.1", "::1"}:
        raise SeedConfigurationError(
            f"{variable_name} must target PostgreSQL on this machine."
        )
    if not database_name or "/" in database_name:
        raise SeedConfigurationError(
            f"{variable_name} must identify exactly one database."
        )
    if not re.fullmatch(r"[A-Za-z0-9_-]+_test", database_name, re.IGNORECASE):
        raise SeedConfigurationError(
            f"{variable_name} database name must end with '_test'."
        )
    return "loopback", port, database_name


def _asyncpg_dsn(database_url: str) -> str:
    """Strip Prisma-only ?schema=public query option before passing to asyncpg."""
    parsed = urlsplit(database_url)
    filtered_params: list[tuple[str, str]] = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key == "schema":
            if value != "public":
                raise SeedConfigurationError(
                    "Non-public PostgreSQL schema parameter is not supported."
                )
            continue
        filtered_params.append((key, value))
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(filtered_params),
            parsed.fragment,
        )
    )


def _validate_seed_environment() -> tuple[str, str]:
    """Fail closed unless DATABASE_URL (and DIRECT_URL if set) target local *_test DB."""
    database_url = os.environ.get("DATABASE_URL", "")
    if not database_url:
        raise SeedConfigurationError(
            "DATABASE_URL must be explicitly set; refusing implicit .env configuration."
        )

    database_target = _test_database_target(database_url, "DATABASE_URL")
    direct_url = os.environ.get("DIRECT_URL")
    if direct_url:
        direct_database_target = _test_database_target(direct_url, "DIRECT_URL")
        if direct_database_target != database_target:
            raise SeedConfigurationError(
                "DIRECT_URL and DATABASE_URL must target the same local test database."
            )

    return _asyncpg_dsn(database_url), database_target[2]


async def _upsert_reference_data(conn: asyncpg.Connection) -> None:
    """Seed system_settings and backend reference tables idempotently."""
    await conn.execute(
        """
        INSERT INTO system_settings (key, value, description, updated_at)
        VALUES ($1, $2::jsonb, $3, NOW())
        ON CONFLICT (key) DO UPDATE SET
            value = EXCLUDED.value,
            description = EXCLUDED.description,
            updated_at = NOW();
        """,
        "cleaning_worker_concurrency",
        json.dumps(4),
        "Maximum concurrent cleaning workers per operation (allowed range 1..32; read at startup)",
    )

    languages = [
        ("c3010000-0000-4000-8000-000000000001", "en", "English", "الإنجليزية", 1),
        ("c3010000-0000-4000-8000-000000000002", "ar", "Arabic", "العربية", 2),
    ]
    for lang_id, iso_code, name_en, name_ar, sort_order in languages:
        await conn.execute(
            """
            INSERT INTO languages_master (id, is_active, iso_code, name_ar, name_en, sort_order)
            VALUES ($1::uuid, TRUE, $2, $3, $4, $5)
            ON CONFLICT DO NOTHING;
            """,
            lang_id,
            iso_code,
            name_ar,
            name_en,
            sort_order,
        )

    countries = [
        (
            "c3020000-0000-4000-8000-000000000001",
            "Jordan",
            "الأردن",
            "Jordanian",
            "أردني",
            "JOR",
            "JO",
            1,
        ),
        (
            "c3020000-0000-4000-8000-000000000002",
            "Palestine",
            "فلسطين",
            "Palestinian",
            "فلسطيني",
            "PSE",
            "PS",
            2,
        ),
        (
            "c3020000-0000-4000-8000-000000000003",
            "United Kingdom",
            "المملكة المتحدة",
            "British",
            "بريطاني",
            "GBR",
            "GB",
            3,
        ),
        (
            "c3020000-0000-4000-8000-000000000004",
            "Germany",
            "ألمانيا",
            "German",
            "ألماني",
            "DEU",
            "DE",
            4,
        ),
    ]
    country_ids_by_iso: dict[str, Any] = {}
    for (
        country_id,
        name_en,
        name_ar,
        nat_en,
        nat_ar,
        iso3,
        iso2,
        sort_order,
    ) in countries:
        await conn.execute(
            """
            INSERT INTO countries (
                id, name_en, name_ar, nationality_name_en, nationality_name_ar,
                iso_code, iso_code2, is_active, sort_order
            )
            VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, TRUE, $8)
            ON CONFLICT DO NOTHING;
            """,
            country_id,
            name_en,
            name_ar,
            nat_en,
            nat_ar,
            iso3,
            iso2,
            sort_order,
        )
        resolved = await conn.fetchval(
            "SELECT id FROM countries WHERE iso_code = $1 LIMIT 1;", iso3
        )
        country_ids_by_iso[iso3] = resolved

    cities = [
        ("c3030000-0000-4000-8000-000000000001", "Amman", "عمّان", "JOR", 1),
        ("c3030000-0000-4000-8000-000000000002", "London", "لندن", "GBR", 2),
        ("c3030000-0000-4000-8000-000000000003", "Berlin", "برلين", "DEU", 3),
    ]
    city_ids_by_name: dict[str, Any] = {}
    for city_id, name_en, name_ar, iso3, sort_order in cities:
        cid = country_ids_by_iso[iso3]
        await conn.execute(
            """
            INSERT INTO cities (id, name_en, name_ar, country_id, is_active, sort_order)
            SELECT $1::uuid, $2::varchar, $3::varchar, $4::uuid, TRUE, $5
            WHERE NOT EXISTS (
                SELECT 1 FROM cities WHERE name_en = $2::varchar AND country_id = $4::uuid
            );
            """,
            city_id,
            name_en,
            name_ar,
            cid,
            sort_order,
        )
        resolved = await conn.fetchval(
            "SELECT id FROM cities WHERE name_en = $1 AND country_id = $2::uuid LIMIT 1;",
            name_en,
            cid,
        )
        city_ids_by_name[name_en] = resolved

    institutions = [
        (
            "c3040000-0000-4000-8000-000000000001",
            "University of Oxford",
            "جامعة أكسفورد",
            "Oxford",
            "أكسفورد",
            "GBR",
            "London",
            "university",
            "seed-inst-oxford",
            1,
        ),
        (
            "c3040000-0000-4000-8000-000000000002",
            "Jordan University of Science and Technology",
            "جامعة العلوم والتكنولوجيا الأردنية",
            "JUST",
            "التكنولوجيا الأردنية",
            "JOR",
            "Amman",
            "university",
            "seed-inst-just",
            2,
        ),
        (
            "c3040000-0000-4000-8000-000000000003",
            "German Academic Exchange Service",
            "الهيئة الألمانية للتبادل الأكاديمي",
            "DAAD",
            "داد",
            "DEU",
            "Berlin",
            "foundation",
            "seed-inst-daad",
            3,
        ),
    ]
    for (
        inst_id,
        name_en,
        name_ar,
        short_en,
        short_ar,
        iso3,
        city_name,
        inst_type,
        ext_id,
        sort_order,
    ) in institutions:
        await conn.execute(
            """
            INSERT INTO institutions (
                id, name_en, name_ar, short_name_en, short_name_ar,
                country_id, city_id, type, external_source_id, is_active, sort_order
            )
            VALUES ($1::uuid, $2, $3, $4, $5, $6::uuid, $7::uuid, $8, $9, TRUE, $10)
            ON CONFLICT DO NOTHING;
            """,
            inst_id,
            name_en,
            name_ar,
            short_en,
            short_ar,
            country_ids_by_iso[iso3],
            city_ids_by_name[city_name],
            inst_type,
            ext_id,
            sort_order,
        )

    categories = [
        (
            "c3050000-0000-4000-8000-000000000001",
            "Engineering and Technology",
            "الهندسة والتكنولوجيا",
            1,
        ),
        (
            "c3050000-0000-4000-8000-000000000002",
            "Health Sciences",
            "العلوم الصحية",
            2,
        ),
    ]
    cat_ids: dict[str, Any] = {}
    for cat_id, name_en, name_ar, sort_order in categories:
        await conn.execute(
            """
            INSERT INTO major_categories (id, name_en, name_ar, is_active, sort_order)
            VALUES ($1::uuid, $2, $3, TRUE, $4)
            ON CONFLICT DO NOTHING;
            """,
            cat_id,
            name_en,
            name_ar,
            sort_order,
        )
        cat_ids[name_en] = await conn.fetchval(
            "SELECT id FROM major_categories WHERE name_en = $1 LIMIT 1;", name_en
        )

    majors = [
        (
            "c3060000-0000-4000-8000-000000000001",
            "Computer Science",
            "علوم الحاسوب",
            "Engineering and Technology",
            "seed-major-cs",
            1,
        ),
        (
            "c3060000-0000-4000-8000-000000000002",
            "Renewable Energy",
            "الطاقة المتجددة",
            "Engineering and Technology",
            "seed-major-re",
            2,
        ),
        (
            "c3060000-0000-4000-8000-000000000003",
            "Public Health",
            "الصحة العامة",
            "Health Sciences",
            "seed-major-ph",
            3,
        ),
    ]
    for major_id, name_en, name_ar, cat_name, ext_id, sort_order in majors:
        await conn.execute(
            """
            INSERT INTO majors (
                id, name_en, name_ar, category_id, external_source_id, is_active, sort_order
            )
            VALUES ($1::uuid, $2, $3, $4::uuid, $5, TRUE, $6)
            ON CONFLICT DO NOTHING;
            """,
            major_id,
            name_en,
            name_ar,
            cat_ids[cat_name],
            ext_id,
            sort_order,
        )

    education_levels = [
        (
            "c3070000-0000-4000-8000-000000000001",
            "bachelor",
            "Bachelor",
            "بكالوريوس",
            1,
        ),
        ("c3070000-0000-4000-8000-000000000002", "master", "Master", "ماجستير", 2),
        ("c3070000-0000-4000-8000-000000000003", "phd", "PhD", "دكتوراه", 3),
    ]
    for level_id, code, name_en, name_ar, sort_order in education_levels:
        await conn.execute(
            """
            INSERT INTO education_levels (id, is_active, code, name_ar, name_en, sort_order)
            VALUES ($1::uuid, TRUE, $2, $3, $4, $5)
            ON CONFLICT DO NOTHING;
            """,
            level_id,
            code,
            name_ar,
            name_en,
            sort_order,
        )

    special_statuses = [
        ("c3080000-0000-4000-8000-000000000001", "Refugee", "لاجئ", 1),
        (
            "c3080000-0000-4000-8000-000000000002",
            "First-Generation Student",
            "طالب جيل أول",
            2,
        ),
    ]
    for status_id, name_en, name_ar, sort_order in special_statuses:
        await conn.execute(
            """
            INSERT INTO special_statuses (id, name_en, name_ar, is_active, sort_order)
            VALUES ($1::uuid, $2, $3, TRUE, $4)
            ON CONFLICT DO NOTHING;
            """,
            status_id,
            name_en,
            name_ar,
            sort_order,
        )

    opportunity_types = [
        (
            "c3090000-0000-4000-8000-000000000001",
            "scholarship",
            "Scholarship",
            "منحة دراسية",
        ),
        ("c3090000-0000-4000-8000-000000000002", "fellowship", "Fellowship", "زمالة"),
        (
            "c3090000-0000-4000-8000-000000000003",
            "research_grant",
            "Research Grant",
            "منحة بحثية",
        ),
    ]
    for type_id, code, name_en, name_ar in opportunity_types:
        await conn.execute(
            """
            INSERT INTO opportunity_types (id, code, name_en, name_ar, is_active)
            VALUES ($1::uuid, $2, $3, $4, TRUE)
            ON CONFLICT DO NOTHING;
            """,
            type_id,
            code,
            name_en,
            name_ar,
        )


async def _upsert_cleaning_fixtures(conn: asyncpg.Connection) -> None:
    """Seed sources, scrape_operations, raw_grant_details, and lease states."""
    now = datetime.now(UTC)

    sources = [
        (
            SOURCE_EN_ID,
            "https://cleaning-test-portal-en.example.edu/scholarships",
            "Cleaning Test Portal EN",
        ),
        (
            SOURCE_AR_ID,
            "https://cleaning-test-portal-ar.example.org/grants",
            "Cleaning Test Portal AR",
        ),
    ]
    for source_id, url, name in sources:
        await conn.execute(
            """
            INSERT INTO sources (id, url, name, is_active, created_at, updated_at)
            VALUES ($1::uuid, $2, $3, TRUE, $4::timestamptz, $4::timestamptz)
            ON CONFLICT (id) DO UPDATE SET
                url = EXCLUDED.url,
                name = EXCLUDED.name,
                is_active = TRUE,
                updated_at = EXCLUDED.updated_at;
            """,
            source_id,
            url,
            name,
            now,
        )

    operations = [
        # (b) Missed 'completed' operation beyond grace_period (10 min ago), no cleaning_results
        (
            OP_MISSED_COMPLETED_ID,
            "cleaning-seed-missed-completed",
            "completed",
            [SOURCE_EN_ID, SOURCE_AR_ID],
            [SOURCE_EN_ID, SOURCE_AR_ID],
            [],
            7,
            now - timedelta(minutes=15),
            now - timedelta(minutes=10),
        ),
        # (b) Missed 'partial' operation beyond grace_period (15 min ago), no cleaning_results
        (
            OP_MISSED_PARTIAL_ID,
            "cleaning-seed-missed-partial",
            "partial",
            [SOURCE_EN_ID, SOURCE_AR_ID],
            [SOURCE_AR_ID],
            [SOURCE_EN_ID],
            2,
            now - timedelta(minutes=20),
            now - timedelta(minutes=15),
        ),
        # (c) Active lease operation (must NOT be re-triggered by 30m reconciliation)
        (
            OP_ACTIVE_LEASE_ID,
            "cleaning-seed-active-lease",
            "completed",
            [SOURCE_EN_ID],
            [SOURCE_EN_ID],
            [],
            2,
            now - timedelta(minutes=25),
            now - timedelta(minutes=20),
        ),
        # (d) Expired lease operation (must be picked up for recovery)
        (
            OP_EXPIRED_LEASE_ID,
            "cleaning-seed-expired-lease",
            "partial",
            [SOURCE_AR_ID],
            [SOURCE_AR_ID],
            [],
            2,
            now - timedelta(minutes=30),
            now - timedelta(minutes=25),
        ),
    ]
    for (
        op_id,
        idemp_key,
        status,
        attempted,
        succeeded,
        failed,
        total_details,
        started_at,
        completed_at,
    ) in operations:
        await conn.execute(
            """
            INSERT INTO scrape_operations (
                id, idempotency_key, status, triggered_by,
                sources_attempted, sources_succeeded, sources_failed,
                total_listings_found, total_details_extracted, total_files_downloaded,
                error_summary, started_at, completed_at
            )
            VALUES ($1::uuid, $2, $3, 'admin_api', $4, $5, $6, $7, $7, 0, '{}'::jsonb, $8::timestamptz, $9::timestamptz)
            ON CONFLICT (id) DO UPDATE SET
                status = EXCLUDED.status,
                sources_attempted = EXCLUDED.sources_attempted,
                sources_succeeded = EXCLUDED.sources_succeeded,
                sources_failed = EXCLUDED.sources_failed,
                total_listings_found = EXCLUDED.total_listings_found,
                total_details_extracted = EXCLUDED.total_details_extracted,
                started_at = EXCLUDED.started_at,
                completed_at = EXCLUDED.completed_at;
            """,
            op_id,
            idemp_key,
            status,
            attempted,
            succeeded,
            failed,
            total_details,
            started_at,
            completed_at,
        )

    # (a) Realistic raw_grant_details fixtures across COMPLETE, INCOMPLETE, INVALID,
    # Arabic/English/HTML, clear/ambiguous dates and funding, plus active/expired leases.
    raw_details: list[dict[str, Any]] = [
        # --- Operation 1: Missed 'completed' beyond grace_period ---
        {
            "id": "c3400000-0000-4000-8000-000000000001",
            "operation_id": OP_MISSED_COMPLETED_ID,
            "source_id": SOURCE_EN_ID,
            "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/stem-2027",
            "title_language": "en",
            "body_language": "en",
            "language_confidence": 0.99,
            "link_verification_status": "valid",
            "final_application_url": "https://apply.oxford-test.example.edu/stem-2027",
            "raw_payload": {
                "schema_version": "1.0",
                "title": "  STEM Excellence &amp; Innovation Fellowship 2027  ",
                "description": (
                    "<div class='content'><style>.x{color:red}</style>"
                    "<script>alert(1)</script><p>Full tuition waiver &amp; annual "
                    "stipend for <strong>Computer Science</strong> master&#39;s students.</p></div>"
                ),
                "provider_institution_name": "University of Oxford",
                "opportunity_type_raw": "Fellowship",
                "eligibility_text": "<p>Open to applicants from Jordan and Palestine.</p>",
                "application_url_candidate": "https://cleaning-test-portal-en.example.edu/apply/stem",
                "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/stem-2027",
                "funding_amount_raw": "25000",
                "funding_currency_raw": "USD",
                "funding_description": "Annual stipend of 25,000 USD plus full tuition",
                "deadline_raw": "2027-03-15T23:59:00Z",
                "is_remote": False,
                "eligible_countries": ["Jordan", "Palestine"],
                "study_locations": ["London"],
                "education_levels": ["Master"],
                "majors": ["Computer Science"],
                "special_statuses": ["First-Generation Student"],
            },
        },
        {
            "id": "c3400000-0000-4000-8000-000000000002",
            "operation_id": OP_MISSED_COMPLETED_ID,
            "source_id": SOURCE_AR_ID,
            "source_url": "https://cleaning-test-portal-ar.example.org/grants/just-2027",
            "title_language": "ar",
            "body_language": "ar",
            "language_confidence": 0.98,
            "link_verification_status": "valid",
            "final_application_url": "https://apply.just-test.example.org/2027",
            "raw_payload": {
                "schema_version": "1.0",
                "title": "منحة جامعة العلوم والتكنولوجيا الأردنية للماجستير 2027",
                "description": (
                    "<p dir='rtl'>تقدم <b>جامعة العلوم والتكنولوجيا الأردنية (JUST)</b> "
                    "منحة دراسية ممولة بالكامل في الطاقة المتجددة &amp; Computer Science.</p>"
                ),
                "provider_institution_name": "جامعة العلوم والتكنولوجيا الأردنية",
                "opportunity_type_raw": "منحة دراسية",
                "eligibility_text": "مفتوحة للطلبة من الأردن وفلسطين.",
                "application_url_candidate": "https://cleaning-test-portal-ar.example.org/apply/just",
                "source_url": "https://cleaning-test-portal-ar.example.org/grants/just-2027",
                "funding_amount_raw": "",
                "funding_currency_raw": None,
                "funding_description": "ممولة بالكامل (تغطي الرسوم الدراسية والسكن)",
                "deadline_raw": "2027-06-30T20:59:00+00:00",
                "is_remote": False,
                "eligible_countries": ["الأردن", "فلسطين"],
                "study_locations": ["عمّان"],
                "education_levels": ["ماجستير"],
                "majors": ["الطاقة المتجددة"],
                "special_statuses": ["لاجئ"],
            },
        },
        {
            "id": "c3400000-0000-4000-8000-000000000003",
            "operation_id": OP_MISSED_COMPLETED_ID,
            "source_id": SOURCE_EN_ID,
            "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/daad-2027",
            "title_language": "en",
            "body_language": "en",
            "language_confidence": 0.96,
            "link_verification_status": "unverified",
            "final_application_url": None,
            "raw_payload": {
                "schema_version": "1.0",
                "title": "DAAD Leadership Scholarship",
                "description": (
                    "<p>Graduate scholarship in Public Health in Berlin. "
                    "Ambiguous deadline and ambiguous currency.</p>"
                ),
                "provider_institution_name": "DAAD",
                "opportunity_type_raw": "Scholarship",
                "eligibility_text": "Open worldwide to graduate students.",
                "application_url_candidate": "https://cleaning-test-portal-en.example.edu/candidate-only",
                "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/daad-2027",
                "funding_amount_raw": "1500",
                "funding_currency_raw": "dollars",
                "funding_description": "Monthly allowance up to 1500 dollars",
                "deadline_raw": "03/04/2027",
                "is_remote": None,
                "eligible_countries": ["worldwide"],
                "study_locations": ["Berlin"],
                "education_levels": ["Master", "PhD"],
                "majors": ["Public Health"],
                "special_statuses": [],
            },
        },
        {
            "id": "c3400000-0000-4000-8000-000000000004",
            "operation_id": OP_MISSED_COMPLETED_ID,
            "source_id": SOURCE_AR_ID,
            "source_url": "https://cleaning-test-portal-ar.example.org/grants/short-title",
            "title_language": "ar",
            "body_language": "ar",
            "language_confidence": 0.95,
            "link_verification_status": "valid",
            "final_application_url": "https://apply.oxford-test.example.edu/research",
            "raw_payload": {
                "schema_version": "1.0",
                "title": "  AB  ",
                "description": "<p>برنامج بحثي متخصص في علوم الحاسوب مع دعم مالي جزئي.</p>",
                "provider_institution_name": "University of Oxford",
                "opportunity_type_raw": "Research Grant",
                "eligibility_text": None,
                "application_url_candidate": None,
                "source_url": "https://cleaning-test-portal-ar.example.org/grants/short-title",
                "funding_amount_raw": None,
                "funding_currency_raw": None,
                "funding_description": "Partial funding available",
                "deadline_raw": "15 رمضان 1448 هـ",
                "is_remote": True,
                "eligible_countries": [],
                "study_locations": [],
                "education_levels": ["PhD"],
                "majors": ["Computer Science"],
                "special_statuses": [],
            },
        },
        {
            "id": "c3400000-0000-4000-8000-000000000005",
            "operation_id": OP_MISSED_COMPLETED_ID,
            "source_id": SOURCE_EN_ID,
            "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/invalid-core",
            "title_language": "en",
            "body_language": "und",
            "language_confidence": 0.5,
            "link_verification_status": "invalid",
            "final_application_url": None,
            "raw_payload": {
                "schema_version": "1.0",
                "title": "Broken Entry Missing Core Content",
                "description": "  x ",
                "provider_institution_name": "",
                "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/invalid-core",
            },
        },
        {
            "id": "c3400000-0000-4000-8000-000000000006",
            "operation_id": OP_MISSED_COMPLETED_ID,
            "source_id": SOURCE_EN_ID,
            "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/invalid-extra",
            "title_language": "en",
            "body_language": "en",
            "language_confidence": 0.9,
            "link_verification_status": "valid",
            "final_application_url": "https://apply.oxford-test.example.edu/extra",
            "raw_payload": {
                "schema_version": "1.0",
                "title": "Payload With Unknown Extra Field",
                "description": "Valid description but contains an unmapped legacy field.",
                "provider_institution_name": "University of Oxford",
                "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/invalid-extra",
                "unexpected_extra_field": "legacy_value",
            },
        },
        {
            "id": "c3400000-0000-4000-8000-000000000007",
            "operation_id": OP_MISSED_COMPLETED_ID,
            "source_id": SOURCE_EN_ID,
            "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/invalid-version",
            "title_language": "en",
            "body_language": "en",
            "language_confidence": 0.9,
            "link_verification_status": "valid",
            "final_application_url": "https://apply.oxford-test.example.edu/v2",
            "raw_payload": {
                "schema_version": "2.0",
                "title": "Unsupported Contract Version Opportunity",
                "description": "Valid body with unsupported contract version.",
                "provider_institution_name": "University of Oxford",
                "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/invalid-version",
            },
        },
        # --- Operation 2: Missed 'partial' beyond grace_period ---
        {
            "id": "c3400000-0000-4000-8000-000000000011",
            "operation_id": OP_MISSED_PARTIAL_ID,
            "source_id": SOURCE_AR_ID,
            "source_url": "https://cleaning-test-portal-ar.example.org/grants/partial-complete",
            "title_language": "ar",
            "body_language": "ar",
            "language_confidence": 0.97,
            "link_verification_status": "valid",
            "final_application_url": "https://apply.daad-test.example.de/ar-2027",
            "raw_payload": {
                "schema_version": "1.0",
                "title": "زمالة البحث العلمي المشترك في برلين 2027",
                "description": "<p>دعم بحثي بقيمة 18000 يورو للباحثين في الهندسة والتكنولوجيا.</p>",
                "provider_institution_name": "German Academic Exchange Service",
                "opportunity_type_raw": "Fellowship",
                "source_url": "https://cleaning-test-portal-ar.example.org/grants/partial-complete",
                "funding_amount_raw": "18000",
                "funding_currency_raw": "EUR",
                "deadline_raw": "2027-09-01T12:00:00Z",
                "eligible_countries": ["Jordan"],
                "study_locations": ["Berlin"],
                "education_levels": ["PhD"],
                "majors": ["Renewable Energy"],
            },
        },
        {
            "id": "c3400000-0000-4000-8000-000000000012",
            "operation_id": OP_MISSED_PARTIAL_ID,
            "source_id": SOURCE_AR_ID,
            "source_url": "https://cleaning-test-portal-ar.example.org/grants/partial-incomplete",
            "title_language": "ar",
            "body_language": "ar",
            "language_confidence": 0.94,
            "link_verification_status": "invalid",
            "final_application_url": None,
            "raw_payload": {
                "schema_version": "1.0",
                "title": "منحة البكالوريوس — رابط التقديم غير صالح",
                "description": "<p>منحة دراسية لدرجة البكالوريوس لكن رابط التقديم فشل في التحقق الأمني.</p>",
                "provider_institution_name": "JUST",
                "opportunity_type_raw": "Scholarship",
                "application_url_candidate": "http://insecure.invalid.example/apply",
                "source_url": "https://cleaning-test-portal-ar.example.org/grants/partial-incomplete",
                "education_levels": ["Bachelor"],
            },
        },
        # --- Operation 3: Active lease (anti-overlap guard) ---
        {
            "id": "c3400000-0000-4000-8000-000000000021",
            "operation_id": OP_ACTIVE_LEASE_ID,
            "source_id": SOURCE_EN_ID,
            "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/active-1",
            "title_language": "en",
            "body_language": "en",
            "language_confidence": 0.98,
            "link_verification_status": "valid",
            "final_application_url": "https://apply.oxford-test.example.edu/active-1",
            "raw_payload": {
                "schema_version": "1.0",
                "title": "Active Lease Scholarship Record 1",
                "description": "<p>Currently leased by an active worker; reconciliation must skip.</p>",
                "provider_institution_name": "University of Oxford",
                "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/active-1",
            },
        },
        {
            "id": "c3400000-0000-4000-8000-000000000022",
            "operation_id": OP_ACTIVE_LEASE_ID,
            "source_id": SOURCE_EN_ID,
            "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/active-2",
            "title_language": "en",
            "body_language": "en",
            "language_confidence": 0.98,
            "link_verification_status": "valid",
            "final_application_url": "https://apply.oxford-test.example.edu/active-2",
            "raw_payload": {
                "schema_version": "1.0",
                "title": "Active Lease Scholarship Record 2 (Pending Sibling)",
                "description": "<p>Pending sibling in an operation that still holds an active lease.</p>",
                "provider_institution_name": "University of Oxford",
                "source_url": "https://cleaning-test-portal-en.example.edu/scholarships/active-2",
            },
        },
        # --- Operation 4: Expired lease (recovery test) ---
        {
            "id": "c3400000-0000-4000-8000-000000000031",
            "operation_id": OP_EXPIRED_LEASE_ID,
            "source_id": SOURCE_AR_ID,
            "source_url": "https://cleaning-test-portal-ar.example.org/grants/expired-1",
            "title_language": "ar",
            "body_language": "ar",
            "language_confidence": 0.97,
            "link_verification_status": "valid",
            "final_application_url": "https://apply.just-test.example.org/expired-1",
            "raw_payload": {
                "schema_version": "1.0",
                "title": "منحة بـ lease منتهية الصلاحية للاستعادة",
                "description": "<p>سجل توقف عامله السابق وانتهى حجزه ويجب استعادته تلقائياً.</p>",
                "provider_institution_name": "JUST",
                "source_url": "https://cleaning-test-portal-ar.example.org/grants/expired-1",
                "deadline_raw": "2027-10-15T23:59:00Z",
            },
        },
        {
            "id": "c3400000-0000-4000-8000-000000000032",
            "operation_id": OP_EXPIRED_LEASE_ID,
            "source_id": SOURCE_AR_ID,
            "source_url": "https://cleaning-test-portal-ar.example.org/grants/expired-2",
            "title_language": "ar",
            "body_language": "ar",
            "language_confidence": 0.97,
            "link_verification_status": "valid",
            "final_application_url": "https://apply.just-test.example.org/expired-2",
            "raw_payload": {
                "schema_version": "1.0",
                "title": "منحة منتظرة ضمن دفعة lease منتهية",
                "description": "<p>سجل منتظر ضمن الدفعة نفسها التي انتهت صلاحية حجزها.</p>",
                "provider_institution_name": "JUST",
                "source_url": "https://cleaning-test-portal-ar.example.org/grants/expired-2",
            },
        },
    ]

    for row in raw_details:
        await conn.execute(
            """
            INSERT INTO raw_grant_details (
                id, operation_id, source_id, source_url, template_version,
                raw_payload, title_language, body_language, language_confidence,
                link_verification_status, final_application_url, status,
                scraped_at, created_at
            )
            VALUES (
                $1::uuid, $2::uuid, $3::uuid, $4, 1,
                $5::jsonb, $6, $7, $8,
                $9, $10, 'extracted',
                $11::timestamptz, $11::timestamptz
            )
            ON CONFLICT (id) DO UPDATE SET
                operation_id = EXCLUDED.operation_id,
                source_id = EXCLUDED.source_id,
                source_url = EXCLUDED.source_url,
                raw_payload = EXCLUDED.raw_payload,
                title_language = EXCLUDED.title_language,
                body_language = EXCLUDED.body_language,
                language_confidence = EXCLUDED.language_confidence,
                link_verification_status = EXCLUDED.link_verification_status,
                final_application_url = EXCLUDED.final_application_url;
            """,
            row["id"],
            row["operation_id"],
            row["source_id"],
            row["source_url"],
            json.dumps(row["raw_payload"]),
            row["title_language"],
            row["body_language"],
            row["language_confidence"],
            row["link_verification_status"],
            row["final_application_url"],
            now,
        )

    # Seed opportunity_cleaning_states for Active Lease (Op 3) and Expired Lease (Op 4)
    cleaning_states: list[
        tuple[
            str,
            str,
            str,
            int,
            int,
            str | None,
            int,
            str | None,
            datetime | None,
            datetime | None,
            datetime | None,
        ]
    ] = [
        # Active lease: PROCESSING with future lease_expires_at
        (
            "c3500000-0000-4000-8000-000000000021",
            "c3400000-0000-4000-8000-000000000021",
            "PROCESSING",
            0,
            3,
            ACTIVE_CLAIM_TOKEN,
            1,
            "seed-active-worker-1",
            now + timedelta(minutes=5),
            now,
            now - timedelta(minutes=1),
        ),
        (
            "c3500000-0000-4000-8000-000000000022",
            "c3400000-0000-4000-8000-000000000022",
            "PENDING",
            0,
            3,
            None,
            0,
            None,
            None,
            None,
            None,
        ),
        # Expired lease: PROCESSING with past lease_expires_at
        (
            "c3500000-0000-4000-8000-000000000031",
            "c3400000-0000-4000-8000-000000000031",
            "PROCESSING",
            0,
            3,
            EXPIRED_CLAIM_TOKEN,
            1,
            "seed-crashed-worker-9",
            now - timedelta(minutes=10),
            now - timedelta(minutes=15),
            now - timedelta(minutes=16),
        ),
        (
            "c3500000-0000-4000-8000-000000000032",
            "c3400000-0000-4000-8000-000000000032",
            "PENDING",
            0,
            3,
            None,
            0,
            None,
            None,
            None,
            None,
        ),
    ]
    for (
        state_id,
        raw_id,
        proc_status,
        retry_count,
        max_retries,
        claim_token,
        fencing_version,
        lease_owner,
        lease_expires_at,
        heartbeat_at,
        state_started_at,
    ) in cleaning_states:
        await conn.execute(
            """
            INSERT INTO opportunity_cleaning_states (
                id, raw_grant_detail_id, processing_status, retry_count, max_retries,
                claim_token, fencing_version, lease_owner, lease_expires_at,
                heartbeat_at, started_at, created_at, updated_at
            )
            VALUES (
                $1::uuid, $2::uuid, $3::cleaning_processing_status, $4, $5,
                $6::uuid, $7, $8, $9,
                $10, $11, $12, $12
            )
            ON CONFLICT (raw_grant_detail_id) DO UPDATE SET
                processing_status = EXCLUDED.processing_status,
                retry_count = EXCLUDED.retry_count,
                max_retries = EXCLUDED.max_retries,
                claim_token = EXCLUDED.claim_token,
                fencing_version = EXCLUDED.fencing_version,
                lease_owner = EXCLUDED.lease_owner,
                lease_expires_at = EXCLUDED.lease_expires_at,
                heartbeat_at = EXCLUDED.heartbeat_at,
                started_at = EXCLUDED.started_at,
                updated_at = EXCLUDED.updated_at;
            """,
            state_id,
            raw_id,
            proc_status,
            retry_count,
            max_retries,
            claim_token,
            fencing_version,
            lease_owner,
            lease_expires_at,
            heartbeat_at,
            state_started_at,
            now,
        )


async def seed(*, skip_schema_setup: bool = False) -> None:
    dsn, db_name = _validate_seed_environment()
    conn = await asyncpg.connect(dsn)
    try:
        if not skip_schema_setup:
            setup_sql = SETUP_SQL_PATH.read_text(encoding="utf-8")
            await conn.execute(setup_sql)
        async with conn.transaction():
            await _upsert_reference_data(conn)
            await _upsert_cleaning_fixtures(conn)
    finally:
        await conn.close()
    print(f"Cleaning test database seeding completed for local database '{db_name}'.")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Set up and seed the isolated local *_test database for Feature 3."
    )
    parser.add_argument(
        "--skip-schema-setup",
        action="store_true",
        help="Skip executing scripts/setup_local_cleaning_test_db.sql before seeding.",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = _parse_args()
    try:
        asyncio.run(seed(skip_schema_setup=args.skip_schema_setup))
    except SeedConfigurationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
