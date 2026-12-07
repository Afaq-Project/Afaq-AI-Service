-- =============================================================================
-- Local Isolated Test Database Setup for Feature 3 (Data Cleaning Pipeline)
-- Target: Local *_test PostgreSQL database ONLY (localhost / 127.0.0.1 / ::1).
--
-- GOVERNANCE (ADR 0003):
-- - Do NOT run against production or staging databases.
-- - Do NOT convert into Prisma migrations inside Afaq-AI-Service.
-- - Idempotent DDL: safe to run multiple times on an empty *_test DB or a
--   *_test DB that already has `prisma db push` scraping tables applied.
-- =============================================================================

-- Fail-closed database name guard (executes before BEGIN/DDL).
-- Host/loopback verification cannot be observed reliably inside SQL; the
-- application seeder's host guard remains authoritative for loopback validation.
DO $$
DECLARE
    v_db_name TEXT := current_database();
BEGIN
    IF v_db_name IS NULL OR right(lower(v_db_name), 5) IS DISTINCT FROM '_test' THEN
        RAISE EXCEPTION 'Refusing to execute setup_local_cleaning_test_db.sql against non-test database "%" (database name must end with "_test").', COALESCE(v_db_name, '<null>');
    END IF;
END
$$;

BEGIN;

-- -----------------------------------------------------------------------------
-- 1. Core Scraping Tables (from prisma/schema.prisma, if not already pushed)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sources (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    url TEXT NOT NULL UNIQUE,
    name TEXT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_by TEXT NULL,
    created_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS scrape_operations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    idempotency_key TEXT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'running',
    triggered_by TEXT NOT NULL DEFAULT 'cron',
    sources_attempted TEXT[] NOT NULL DEFAULT '{}',
    sources_succeeded TEXT[] NOT NULL DEFAULT '{}',
    sources_failed TEXT[] NOT NULL DEFAULT '{}',
    total_listings_found INTEGER NOT NULL DEFAULT 0,
    total_details_extracted INTEGER NOT NULL DEFAULT 0,
    total_files_downloaded INTEGER NOT NULL DEFAULT 0,
    error_summary JSONB NOT NULL DEFAULT '{}',
    started_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ(6) NULL
);

CREATE TABLE IF NOT EXISTS raw_listings (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    operation_id UUID NOT NULL REFERENCES scrape_operations(id) ON DELETE CASCADE,
    source_id UUID NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    parent_id UUID NULL REFERENCES raw_listings(id) ON DELETE SET NULL,
    root_listing_id UUID NULL,
    page_number INTEGER NOT NULL DEFAULT 1,
    tree_depth INTEGER NOT NULL DEFAULT 0,
    discovered_url TEXT NOT NULL,
    card_title_preview TEXT NULL,
    card_snippet_preview TEXT NULL,
    card_image_url TEXT NULL,
    listing_page_url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending_detail_crawl',
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 3,
    extraction_errors JSONB NULL,
    scraped_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW(),
    CONSTRAINT unique_source_discovered_url UNIQUE (source_id, discovered_url)
);

CREATE TABLE IF NOT EXISTS raw_grant_details (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    listing_id UUID NULL REFERENCES raw_listings(id) ON DELETE SET NULL,
    opportunity_group_id UUID NULL,
    operation_id UUID NOT NULL REFERENCES scrape_operations(id) ON DELETE CASCADE,
    source_id UUID NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    template_id UUID NULL,
    source_url TEXT NOT NULL,
    template_version INTEGER NOT NULL DEFAULT 1,
    raw_payload JSONB NOT NULL DEFAULT '{}',
    image_url TEXT NULL,
    title_language TEXT NOT NULL DEFAULT 'und',
    body_language TEXT NOT NULL DEFAULT 'und',
    language_confidence DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    link_verification_status TEXT NOT NULL DEFAULT 'unverified',
    final_application_url TEXT NULL,
    is_legitimate_domain BOOLEAN NULL,
    has_attachment BOOLEAN NOT NULL DEFAULT FALSE,
    attachment_s3_key TEXT NULL,
    attachment_metadata JSONB NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 3,
    extraction_errors JSONB NULL,
    error_message TEXT NULL,
    scraped_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW()
);

-- -----------------------------------------------------------------------------
-- 2. Central Backend Reference & Shared Tables (matching docs/schema.prisma)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS countries (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name_en VARCHAR(100) NOT NULL,
    name_ar VARCHAR(100) NOT NULL,
    nationality_name_en VARCHAR(100) NULL,
    nationality_name_ar VARCHAR(100) NULL,
    iso_code VARCHAR(3) NULL UNIQUE,
    iso_code2 VARCHAR(2) NULL UNIQUE,
    region_en VARCHAR(100) NULL,
    region_ar VARCHAR(100) NULL,
    phone_code VARCHAR(10) NULL,
    flag_emoji VARCHAR(10) NULL,
    external_source_id VARCHAR(100) NULL UNIQUE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_countries_name_en ON countries (name_en);

CREATE TABLE IF NOT EXISTS cities (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name_en VARCHAR(150) NOT NULL,
    name_ar VARCHAR(150) NOT NULL,
    country_id UUID NOT NULL REFERENCES countries(id) ON DELETE CASCADE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_cities_country_id ON cities (country_id);

CREATE TABLE IF NOT EXISTS institutions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name_en VARCHAR(255) NOT NULL,
    name_ar VARCHAR(255) NOT NULL,
    short_name_en VARCHAR(100) NULL,
    short_name_ar VARCHAR(100) NULL,
    country_id UUID NULL REFERENCES countries(id),
    city_id UUID NULL REFERENCES cities(id),
    type VARCHAR(50) NULL,
    website_url TEXT NULL,
    logo_url TEXT NULL,
    external_source_id VARCHAR(100) NULL UNIQUE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_institutions_country_id ON institutions (country_id);
CREATE INDEX IF NOT EXISTS idx_institutions_city_id ON institutions (city_id);
CREATE INDEX IF NOT EXISTS idx_institutions_type ON institutions (type);

CREATE TABLE IF NOT EXISTS major_categories (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name_en VARCHAR(150) NOT NULL UNIQUE,
    name_ar VARCHAR(150) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS majors (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name_en VARCHAR(255) NOT NULL,
    name_ar VARCHAR(255) NOT NULL,
    category_id UUID NULL REFERENCES major_categories(id),
    external_source_id VARCHAR(100) NULL UNIQUE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_majors_category_id ON majors (category_id);

CREATE TABLE IF NOT EXISTS education_levels (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    code VARCHAR(50) NOT NULL UNIQUE,
    name_ar VARCHAR(100) NOT NULL,
    name_en VARCHAR(100) NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS special_statuses (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name_en VARCHAR(100) NOT NULL UNIQUE,
    name_ar VARCHAR(100) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS languages_master (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    iso_code VARCHAR(5) NULL UNIQUE,
    name_ar VARCHAR(100) NOT NULL,
    name_en VARCHAR(100) NOT NULL UNIQUE,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS system_settings (
    key VARCHAR(100) PRIMARY KEY,
    value JSONB NOT NULL,
    description TEXT NULL,
    updated_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS change_log (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    table_name TEXT NOT NULL,
    record_id UUID NOT NULL,
    action TEXT NOT NULL,
    old_data JSONB NULL,
    new_data JSONB NULL,
    changed_by UUID NULL,
    changed_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_change_log_table_record ON change_log (table_name, record_id);
CREATE INDEX IF NOT EXISTS idx_change_log_changed_at ON change_log (changed_at);

-- -----------------------------------------------------------------------------
-- 3. Feature 3 Enums, Tables, Constraints & Indexes (matching PR Migration Draft)
-- -----------------------------------------------------------------------------
DO $$ BEGIN
    CREATE TYPE cleaning_processing_status AS ENUM ('PENDING', 'PROCESSING', 'COMPLETED', 'FAILED');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE input_classification AS ENUM ('COMPLETE', 'INCOMPLETE', 'INVALID');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE opportunity_cleaning_status AS ENUM ('COMPLETE', 'INCOMPLETE');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE cleaning_result_outcome AS ENUM ('COMPLETE', 'INCOMPLETE', 'FAILURE');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE opportunity_publication_status AS ENUM ('DRAFT', 'PUBLISHED', 'ARCHIVED');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS opportunity_types (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    code VARCHAR(50) NOT NULL UNIQUE,
    name_en VARCHAR(100) NOT NULL,
    name_ar VARCHAR(100) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS opportunity_cleaning_states (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    raw_grant_detail_id UUID NOT NULL UNIQUE REFERENCES raw_grant_details(id) ON DELETE RESTRICT,
    processing_status cleaning_processing_status NOT NULL DEFAULT 'PENDING',
    input_classification input_classification NULL,
    missing_fields TEXT[] NOT NULL DEFAULT '{}',
    classification_diagnostics JSONB NULL,
    retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    max_retries INTEGER NOT NULL DEFAULT 3 CHECK (max_retries > 0),
    claim_token UUID NULL,
    fencing_version BIGINT NOT NULL DEFAULT 0 CHECK (fencing_version >= 0),
    lease_owner VARCHAR(128) NULL,
    lease_expires_at TIMESTAMPTZ(6) NULL,
    heartbeat_at TIMESTAMPTZ(6) NULL,
    last_error_code VARCHAR(64) NULL,
    last_error_message VARCHAR(512) NULL,
    assessed_at TIMESTAMPTZ(6) NULL,
    started_at TIMESTAMPTZ(6) NULL,
    completed_at TIMESTAMPTZ(6) NULL,
    created_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ocs_claim_eligible
    ON opportunity_cleaning_states (processing_status, lease_expires_at)
    WHERE processing_status IN ('PENDING', 'PROCESSING');

CREATE INDEX IF NOT EXISTS idx_ocs_classification
    ON opportunity_cleaning_states (input_classification);

CREATE TABLE IF NOT EXISTS opportunities (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    raw_grant_detail_id UUID NOT NULL UNIQUE REFERENCES raw_grant_details(id) ON DELETE RESTRICT,
    source_id UUID NOT NULL REFERENCES sources(id) ON DELETE RESTRICT,
    opportunity_group_id UUID NULL,
    language_id UUID NULL REFERENCES languages_master(id) ON DELETE RESTRICT,
    provider_institution_id UUID NULL REFERENCES institutions(id) ON DELETE RESTRICT,
    opportunity_type_id UUID NULL REFERENCES opportunity_types(id) ON DELETE RESTRICT,
    title TEXT NULL,
    description TEXT NULL,
    eligibility_text TEXT NULL,
    application_url TEXT NULL,
    source_url TEXT NOT NULL,
    funding_amount DECIMAL(18, 2) NULL CHECK (funding_amount IS NULL OR funding_amount >= 0),
    funding_currency_code CHAR(3) NULL CHECK (funding_currency_code IS NULL OR funding_currency_code ~ '^[A-Z]{3}$'),
    funding_description TEXT NULL,
    deadline TIMESTAMPTZ(6) NULL,
    is_remote BOOLEAN NULL,
    cleaning_status opportunity_cleaning_status NOT NULL,
    publication_status opportunity_publication_status NOT NULL DEFAULT 'DRAFT',
    is_human_reviewed BOOLEAN NOT NULL DEFAULT FALSE,
    reviewed_by UUID NULL,
    reviewed_at TIMESTAMPTZ(6) NULL,
    content_hash VARCHAR(64) NULL,
    created_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_opp_source_pub
    ON opportunities (source_id, publication_status);

CREATE INDEX IF NOT EXISTS idx_opp_group_id
    ON opportunities (opportunity_group_id)
    WHERE opportunity_group_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_opp_content_hash
    ON opportunities (content_hash)
    WHERE content_hash IS NOT NULL;

CREATE TABLE IF NOT EXISTS cleaning_results (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    raw_grant_detail_id UUID NOT NULL UNIQUE REFERENCES raw_grant_details(id) ON DELETE RESTRICT,
    completed_opportunity_id UUID NULL UNIQUE REFERENCES opportunities(id) ON DELETE RESTRICT,
    outcome cleaning_result_outcome NOT NULL,
    input_contract_version VARCHAR(50) NULL,
    failure_stage VARCHAR(32) NULL,
    failure_code VARCHAR(64) NULL,
    error_reasons JSONB NULL,
    diagnostics JSONB NULL,
    completed_at TIMESTAMPTZ(6) NOT NULL,
    created_at TIMESTAMPTZ(6) NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_cleaning_results_outcome_opportunity CHECK (
        (outcome = 'FAILURE' AND completed_opportunity_id IS NULL)
        OR
        (outcome IN ('COMPLETE', 'INCOMPLETE') AND completed_opportunity_id IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_cr_outcome_raw
    ON cleaning_results (outcome, raw_grant_detail_id);

CREATE TABLE IF NOT EXISTS opportunity_countries (
    opportunity_id UUID NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    country_id UUID NOT NULL REFERENCES countries(id) ON DELETE RESTRICT,
    PRIMARY KEY (opportunity_id, country_id)
);

CREATE TABLE IF NOT EXISTS opportunity_cities (
    opportunity_id UUID NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    city_id UUID NOT NULL REFERENCES cities(id) ON DELETE RESTRICT,
    PRIMARY KEY (opportunity_id, city_id)
);

CREATE TABLE IF NOT EXISTS opportunity_education_levels (
    opportunity_id UUID NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    education_level_id UUID NOT NULL REFERENCES education_levels(id) ON DELETE RESTRICT,
    PRIMARY KEY (opportunity_id, education_level_id)
);

CREATE TABLE IF NOT EXISTS opportunity_majors (
    opportunity_id UUID NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    major_id UUID NOT NULL REFERENCES majors(id) ON DELETE RESTRICT,
    PRIMARY KEY (opportunity_id, major_id)
);

CREATE TABLE IF NOT EXISTS opportunity_special_statuses (
    opportunity_id UUID NOT NULL REFERENCES opportunities(id) ON DELETE CASCADE,
    special_status_id UUID NOT NULL REFERENCES special_statuses(id) ON DELETE RESTRICT,
    PRIMARY KEY (opportunity_id, special_status_id)
);

CREATE INDEX IF NOT EXISTS idx_rgd_operation_id
    ON raw_grant_details (operation_id);

CREATE INDEX IF NOT EXISTS idx_so_completed_reconciliation
    ON scrape_operations (status, completed_at)
    WHERE status IN ('completed', 'partial');

COMMIT;
