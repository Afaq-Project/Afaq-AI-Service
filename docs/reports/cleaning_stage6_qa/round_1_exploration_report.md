# Round 1 Exploration Report — Feature 3 Data Cleaning Module (Stage 6 QA)

## Baseline Verification
- **Local Test DB (`afaq-ai-test-postgres:5436/afaq_test`):** Running and seeded idempotently via `scripts/seed_cleaning_test_db.py`.
- **Existing Tests:** `99` unit tests passed (`tests/unit/modules/cleaning/`), `19` integration tests passed (`tests/integration/modules/cleaning/`).
- **Scoped Lint/Format:** `ruff check` and `black --check` passed on all 30 Feature 3 cleaning files.
- **Security/Architecture Baseline:** `gitleaks` (0 leaks), `trivy` (0 CRITICAL; 1 HIGH in `nltk`, outside cleaning scope), `enola check` (exit 0), `archmap` (0 cycles, 0 layer violations). Pre-existing `tests/architecture/` failure is in `scraping_repository` (`src/api/protocols.py:278`), outside cleaning scope.

## Consolidated Issues Identified

### High Severity
1. **Exhausted retries wedge records in `PROCESSING` forever & block `OperationCleaningCompletedEvent`** (`cleaning_repository.py`, `cleaning_orchestrator_service.py`): Records with `retry_count >= max_retries` and expired leases remain in `PROCESSING` with no `cleaning_results` row, preventing `pending_or_processing_count == 0`.
2. **`is_human_reviewed` protection leaves `opportunity_cleaning_states` non-terminal** (`cleaning_repository.py`, `cleaning_orchestrator_service.py`): Raises `CleaningReviewedRecordError` without terminalizing `ocs` or inserting `cleaning_results`, causing 3 retries and permanent wedging.
3. **Circuit breaker is not shared across callers/runs** (`src/api/protocols.py`): New `CircuitBreakerService` instances are created per factory call instead of sharing state between `ScraperCoordinator`, `CleaningOrchestratorService`, and `ReconciliationSchedulerService`.
4. **Network I/O performed while holding `self._lock_guard`** (`cleaning_repository.py`): `pool.acquire()` / `conn.fetchval()` / `pool.release()` inside `async with self._lock_guard:` can block all advisory lock operations on a socket timeout.
5. **Unhandled `RecursionError` on deeply nested JSON before depth check** (`payload_classifier_service.py`, `cleaning_repository.py`): `json.loads` / `json.dumps` execute before `_measure_json_depth`, crashing `claim_next_records` as `CleaningInfrastructureError` or stalling records.
6. **Unhandled `decimal.InvalidOperation` & `DECIMAL(18, 2)` overflow in `parse_funding`** (`content_normalizer_service.py`, `quality_gate_service.py`): >= 27-digit tokens crash `Decimal.quantize()`, and 17–26 digit tokens cause PostgreSQL `22003` overflow.

### Medium Severity
7. **Contract/config & URL scheme gaps in `PayloadClassifierService` / `ContentNormalizerService`**: Missing `http`/`https` scheme validation on `source_url` & `final_application_url`; hardcoded `200_000` limit on `StrictLimitedStr`; unbounded list lengths on `RawOpportunityPayloadV1`.
8. **`body_language = 'und'` masks valid `title_language`** (`content_normalizer_service.py`).
9. **HTML-escaped tags survive `normalize_plain_text`** (`content_normalizer_service.py`).
10. **Conflicting inline vs explicit currency silently overwritten** (`content_normalizer_service.py`).
11. **Reference snapshot index rebuilt on every `match()` call** (`reference_matcher_service.py`).
12. **Schema audit columns unpopulated** (`cleaning_repository.py`): `input_contract_version`, `failure_stage`, `input_classification`, `missing_fields`, `classification_diagnostics`, `assessed_at`.
13. **Lifespan shutdown does not await in-flight post-scrape cleaning tasks & couples `main.py` to `CleaningRepository`** (`src/main.py`, `coordinator.py`).
14. **Test suite gaps** (`tests/unit/modules/cleaning/`, `tests/integration/modules/cleaning/`): Missing `caplog` log-hygiene test (T-6.1), tautological `retry_count` assertion in `UT-16`, `IT-04` mid-flight concurrency isolation not tested, plus missing edge-case/boundary tests.

### Low Severity
15. **`_compute_content_hash` uses `deadline.isoformat()` without normalizing to UTC** (`quality_gate_service.py`).
16. **Chained raw `asyncpg` exception in `CleaningRepository.connect()`** (`cleaning_repository.py`).

## Remediation Plan & System Impact
- **Domain Services & Models (`src/modules/cleaning/`):** Harden JSON depth/size/list bounds, URL scheme validation, `Decimal` overflow, `'und'` language fallback, HTML unescaping, currency conflict handling, reference snapshot caching, and UTC hash normalization. **Impact:** Pure in-memory; preserves all existing valid inputs while preventing crashes and silent data corruption.
- **Repository & Orchestration (`cleaning_repository.py`, `cleaning_orchestrator_service.py`, `src/api/protocols.py`, `src/main.py`):** Add dead-letter terminalization for exhausted retries, terminalize `is_human_reviewed` skips without overwriting `opportunities`, move DB I/O outside `_lock_guard`, share `CircuitBreakerService` singleton, populate audit columns, and cleanly drain post-scrape background tasks in `lifespan`. **Impact:** Eliminates operation wedging and shutdown race conditions; backward-compatible with `ScraperCoordinator`.
- **Tests (`tests/unit/modules/cleaning/`, `tests/integration/modules/cleaning/`):** Fix tautological assertions and add targeted unit + local DB integration tests for every fixed defect and T-6.1 log hygiene.
