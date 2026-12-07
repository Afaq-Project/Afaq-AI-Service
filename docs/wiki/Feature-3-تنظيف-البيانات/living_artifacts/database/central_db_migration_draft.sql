-- =============================================================================
-- Additive Migration Draft for Central Database Repository (ADR 0003)
-- Target Engine: PostgreSQL 15+
-- Feature 3: Data Cleaning & Normalization Pipeline
--
-- GOVERNANCE:
-- 1. Apply ONLY via Central Database Repository CI on the isolated test DB during dev.
-- 2. Expand-and-contract safe: strictly additive DDL, zero destructive drops.
-- 3. Validated against checked-in schemas:
--    - prisma/schema.prisma: raw_grant_details, sources, scrape_operations, match_scores
--    - docs/schema.prisma: countries, cities, institutions, majors, education_levels,
--      languages_master, special_statuses, system_settings, change_log
-- =============================================================================

BEGIN;

-- 1. Enums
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

-- 2. Opportunity Types Taxonomy (confirmed absent in docs/schema.prisma & prisma/schema.prisma; added by Feature 3)
CREATE TABLE IF NOT EXISTS opportunity_types (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    code VARCHAR(50) NOT NULL UNIQUE,
    name_en VARCHAR(100) NOT NULL,
    name_ar VARCHAR(100) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);

-- 3. Opportunity Cleaning State (Claim, Lease & Fencing)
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

-- Partial composite index optimized for atomic claim, expired lease reclaim,
-- and active-lease exclusion in the 30-minute reconciliation sweep
CREATE INDEX IF NOT EXISTS idx_ocs_claim_eligible
    ON opportunity_cleaning_states (processing_status, lease_expires_at)
    WHERE processing_status IN ('PENDING', 'PROCESSING');

CREATE INDEX IF NOT EXISTS idx_ocs_classification
    ON opportunity_cleaning_states (input_classification);

-- 4. Canonical opportunities Table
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

-- 5. Final Cleaning Results (One terminal row per RawGrantDetail)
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

-- 6. Reference Junction Tables (bound to docs/schema.prisma UUID PKs)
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

-- 7. Supporting indexes on existing scraping tables for batching & 30-minute reconciliation sweep
-- Note: prisma/schema.prisma already declares @@index([operation_id]) on raw_grant_details
-- (default Prisma name: raw_grant_details_operation_id_idx). Central PR may skip if already indexed.
CREATE INDEX IF NOT EXISTS idx_rgd_operation_id
    ON raw_grant_details (operation_id);

-- Include completed and partial operations; status literals are lowercase in OperationStatus.
CREATE INDEX IF NOT EXISTS idx_so_completed_reconciliation
    ON scrape_operations (status, completed_at)
    WHERE status IN ('completed', 'partial');

-- 8. Seed Feature 3 default concurrency setting in existing system_settings table (docs/schema.prisma)
INSERT INTO system_settings (key, value, description, updated_at)
VALUES (
    'cleaning_worker_concurrency',
    '4'::jsonb,
    'Maximum concurrent cleaning workers per operation (allowed range 1..32; read at startup)',
    NOW()
)
ON CONFLICT (key) DO NOTHING;

-- Central integration notes:
-- - Reuse existing system_settings and change_log(table_name, record_id, action, old_data,
--   new_data, changed_by, changed_at) for human-review audit. Do not create duplicate tables.
-- - During central integration, update match_scores.opportunity_id (currently referencing
--   cleaned_opportunities.id in prisma/schema.prisma) to reference opportunities(id), and
--   review saved_opportunities.opportunity_id (docs/schema.prisma) alignment.

COMMIT;
