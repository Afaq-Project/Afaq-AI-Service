---
id: 01M8KEX4MAS6S9A8FFRCT2DAX3
---
# التصميم منخفض المستوى (LLD): خدمة تنظيف البيانات (Feature 3)

- **المشروع:** `Afaq-AI-Service` (Modular Monolith — Clean Architecture — Python / FastAPI / Pydantic v2 / PostgreSQL / Prisma)
- **الحالة:** جاهز للمراجعة والتنفيذ — محدّث بإضافة مهمة المطابقة الدورية (`Reconciliation Scheduler` كل 30 دقيقة وحماية الدفعات النشطة)
- **التاريخ:** 2026-11-27
- **المرجع الأب (HLD / RFC):** `تصميم عالي المستوى لخدمة تنظيف البيانات (Feature 3).md`
- **المراجع الحاكمة:** `متطلبات خدمة تنظيف البيانات حسب المراحل.md`، `مسودة المخطط الافتراضي لخدمة الفرص والتنظيف.md`، `ADR 0001`، `ADR 0002`، `ADR 0003`، `IMPL-001`، `AGENT.md`، و`ARCHITECTURAL_RULES_AND_BOUNDARIES.md`.

---

## 1. السياق والنطاق وربط التصميم عالي المستوى (Context, Scope, and HLD Link)

### 1.1 الارتباط بـ HLD والقرارات المعمارية
يترجم هذا التصميم قرارات التصميم عالي المستوى (`Feature 3 HLD`) إلى مواصفة دقيقة جاهزة للتنفيذ لإضافة مسار **التنظيف والتطبيع والمطابقة المرجعية (`src/modules/cleaning/`)** كمرحلة ثالثة مستقلة في معمارية `Afaq-AI-Service` بعد اكتمال عملية الكشط (`ScrapeOperation`). يلتزم التصميم بصرامة بما يلي:
- **حجز السجلات وإدارة التوازي (`ADR 0002`):** حجز ذري بـ lease مدتها 5 دقائق، وتجديد (heartbeat) كل دقيقة، ورمز fencing (`claim_token` + `fencing_version`)، وقراءة `cleaning_worker_concurrency` من جدول `system_settings` عند بدء تشغيل التطبيق وتثبيت قيمته في العملية، وبوابة جاهزية قاعدة البيانات (`Database Readiness Gate`) مع `CircuitBreaker`.
- **الاستعادة الدورية للدفعات الفائتة (`Reconciliation Cron — 30 min`):** مهمة دورية تعمل كل **30 دقيقة** لفحص قاعدة البيانات واكتشاف أي عمليات `ScrapeOperation` مكتملة لم تُعالج أو توقفت بسبب انقطاع الاتصال بقاعدة البيانات أو فقدان إشارة الاكتمال، مع **حماية متعددة الطبقات تمنع تماماً إعادة تشغيل أي دفعة قيد المعالجة حالياً**.
- **ملكية قاعدة البيانات المركزية (`ADR 0003`):** لا يحتوي مستودع `Afaq-AI-Service` على `prisma/schema.prisma` أو `migrations/` مستقلة؛ تُسلّم تغييرات المخطط عبر Pull Request إلى مستودع قاعدة البيانات المركزي، وتستهلك الخدمة حزمة Prisma Client المنشورة بصلاحيات DML فقط.
- **الحدود المعمارية (`ARCH-001` إلى `ARCH-009`):** حصر جذر الوحدة بملفات `__init__.py` و`models.py` و`exceptions.py`، ووضع جميع الخدمات في `services/*_service.py`، وعزل منطق التحويل المحض عن الوصول لقاعدة البيانات (`CleaningRepository`)، ومنع أي استدعاءات شبكة أو متصفح أو اعتماد على طبقة `src/api/`.
- **دمج المرحلتين 2 و3 في المرحلة 2 (`IMPL-001`):** تنفيذ فحص عقد JSON (`schema_version == "1.0"`) وربط الحقول المفاهيمي والتصنيف (`COMPLETE` / `INCOMPLETE` / `INVALID`) في خطوة واحدة حتمية دون أي استعلام قاعدة بيانات.

### 1.2 نطاق الميزة (Feature Scope)
**ضمن النطاق:**
- تعديل `RawOpportunityPayload` ومنتج الكشط لإصدار `schema_version: Literal["1.0"]` صراحةً داخل `raw_payload`، واستدعاء `CleaningOrchestratorService` داخلياً بعد `COMMIT` اكتمال `ScrapeOperation`.
- تنفيذ المراحل الست (Phases 1–6): الحجز الذري والاستعادة (`Phase 1`)، فحص العقد والتصنيف والربط المفاهيمي (`Phase 2`)، تطبيع النصوص والتواريخ والتمويل ومطابقة الكيانات المرجعية المحافظة (`Phase 3`)، بوابة التحقق والاكتمال في الذاكرة (`Phase 4`)، الحفظ الذري لكل سجل على حدة (`Phase 5`)، ومتابعة اكتمال الدفعة وإصدار إشارة الاكتمال (`Phase 6`).
- إضافة مهمة مجدولة (`ReconciliationSchedulerService`) تعمل كل **30 دقيقة** لاكتشاف الدفعات المكتملة غير المعالجة أو المتوقفة وتشغيل التنظيف عليها بأمان دون التداخل مع الدفعات النشطة.

**خارج النطاق (Explicit Non-Goals):**
- إضافة أي REST API endpoint عام جديد لتشغيل التنظيف يدوياً.
- تعديل `RawGrantDetail.raw_payload` أو استبدال تعديلات المراجعة البشرية بصمت.
- إجراء أي اتصال شبكي، أو حل DNS، أو تشغيل Playwright/Browser، أو تنزيل مرفقات.
- إنشاء صفوف جديدة في جداول `core` المرجعية أو إنشاء جدول `CleaningRun` أو جدول عملات أو حفظ نتائج وسيطة في قاعدة البيانات.
- النشر (`PUBLISHED`) أو خوارزميات المطابقة مع المستخدمين (`Matching`).

### 1.3 خريطة الملفات المرجعية الحية (Living Artifacts Map)

| الملف المرجعي (Artifact) | مسار الهدف في المستودع (Target Repository Path) | المسار في الحزمة | الدور |
| --- | --- | --- | --- |
| Input Payload JSON Schema | `specs/003-data-cleaning-pipeline/contracts/raw_opportunity_payload_v1.0.schema.json` | `living_artifacts/contracts/raw_opportunity_payload_v1.0.schema.json` | العقد الرسمي لـ `RawOpportunityPayload` الإصدار `1.0` |
| Internal Event / Scheduler Contracts | `specs/003-data-cleaning-pipeline/contracts/internal_cleaning_contracts.yaml` | `living_artifacts/contracts/internal_cleaning_contracts.yaml` | عقود الاستدعاء الداخلي، مهمة الـ 30 دقيقة، وإشارة اكتمال العملية |
| Central DB Prisma Delta (PR) | `<central-db-repo>/prisma/schema.prisma` (PR Delta) | `living_artifacts/database/central_db_pr_schema_delta.prisma` | دلتا النماذج والعلاقات والـ enums لطلب التغيير في المستودع المركزي |
| Central DB Migration Draft | `<central-db-repo>/prisma/migrations/<ts>_feature_3_cleaning/migration.sql` | `living_artifacts/database/central_db_migration_draft.sql` | مسودة SQL DDL التزايدية والفهارس (بما فيها فهرس الـ reconciliation) والقيود |
| Test Scenarios Matrix | `specs/003-data-cleaning-pipeline/test_scenarios_matrix.md` | `living_artifacts/testing/test_scenarios_matrix.md` | مصفوفة اختبارات الوحدة والتكامل والتزامن والـ Reconciliation Cron |

---

## 2. دلتا هيكل المجلدات والملفات (Directory and File Structure Delta)

يحترم هذا الهيكل قاعدة `ARCH-009` (حصر جذر `src/modules/cleaning/` بثلاثة ملفات فقط، وتسمية جميع الخدمات بلاحقة `*_service.py` داخل `services/`) وقاعدة `ARCH-004` (عدم اعتماد `modules` على `src/api/`)، وقاعدة `ADR 0003` (عدم وجود `migrations/` محلية داخل `Afaq-AI-Service`).

```text
src/
├── main.py                                                      [Modified] ربط بدء وإيقاف ReconciliationSchedulerService بدورة حياة FastAPI lifespan
├── modules/
│   ├── cleaning/                                                [New] وحدة التنظيف والتطبيع
│   │   ├── __init__.py                                          [New] تصدير الواجهات العامة والنماذج والاستثناءات
│   │   ├── models.py                                            [New] نماذج Pydantic للمراحل والنتائج والتشخيصات والـ Protocols الداخلية
│   │   ├── exceptions.py                                        [New] هرمية استثناءات مجال التنظيف ورموز الأخطاء الثابتة
│   │   └── services/                                            [New] خدمات المجال (بلاحقة *_service.py)
│   │       ├── __init__.py                                      [New] تصدير خدمات التنظيف
│   │       ├── cleaning_orchestrator_service.py                 [New] تنسيق دفعة operation_id وإدارة workers وقفل العملية
│   │       ├── reconciliation_scheduler_service.py              [New] مهمة دورية كل 30 دقيقة لفحص الدفعات غير المعالجة بأمان
│   │       ├── circuit_breaker_service.py                       [New] بوابة جاهزية قاعدة البيانات وCircuit Breaker
│   │       ├── payload_classifier_service.py                    [New] المرحلة 2: فحص العقد v1.0 والربط المفاهيمي والتصنيف
│   │       ├── content_normalizer_service.py                    [New] المرحلة 3أ: تطبيع النصوص (plain text/NFKC) والتواريخ والتمويل
│   │       ├── reference_matcher_service.py                     [New] المرحلة 3ب: مطابقة الكيانات المرجعية المحافظة (Strategies)
│   │       └── quality_gate_service.py                          [New] المرحلة 4: التحقق النهائي في الذاكرة وتصنيف complete/incomplete
│   ├── core/
│   │   ├── config/settings.py                                   [Modified] إضافة إعدادات circuit breaker، حدود JSON، وفترة الـ cron (1800s) وgrace period (120s)
│   │   └── database/repositories/
│   │       └── cleaning_repository.py                           [New] مستودع البيانات: claim/reclaim ذري، heartbeat، advisory locks، فحص الدفعات المتوقفة، وحفظ finalization
│   └── scraping/
│       ├── models.py                                            [Modified] إضافة حقل schema_version: Literal["1.0"] إلى RawOpportunityPayload
│       └── services/
│           └── scraper_service.py                               [Modified] إصدار schema_version في JSON واستدعاء CleaningTriggerProtocol بعد commit اكتمال ScrapeOperation
└── tests/
    ├── unit/modules/cleaning/                                   [New] اختبارات وحدة معزولة في الذاكرة (بدون DB أو شبكة أو assertions زمنية)
    │   ├── test_payload_classifier_service.py                   [New]
    │   ├── test_content_normalizer_service.py                   [New]
    │   ├── test_reference_matcher_service.py                    [New]
    │   ├── test_quality_gate_service.py                         [New]
    │   ├── test_circuit_breaker_service.py                      [New]
    │   ├── test_cleaning_orchestrator_service.py                [New]
    │   └── test_reconciliation_scheduler_service.py             [New] اختبارات جدولة الـ 30 دقيقة وتخطي الدفعات النشطة أو عند فتح الـ circuit breaker
    └── integration/modules/cleaning/                            [New] اختبارات تكامل مع قاعدة الاختبار المخصصة (PostgreSQL)
        ├── conftest.py                                          [New]
        ├── test_atomic_claim_and_fencing.py                     [New]
        ├── test_finalization_idempotency_and_rollback.py        [New]
        └── test_operation_completion_and_reconciliation.py      [New] اختبارات استبعاد الدفعات النشطة وgrace period وadvisory locks
```

> **ملاحظة حوكمة (`ARCH-001` / `AGENT.md`):** يُقترح لاحقاً (بموافقة صريحة من المستخدم فقط، دون تعديل ملفات القواعد تلقائياً) إضافة قواعد في `tests/architecture/test_architecture.py` و`enola-intent.yaml` تضمن عدم استيراد `src.modules.cleaning` لأي من `httpx` أو `playwright` أو `crawl4ai` أو `src.modules.scraping` أو `src.api`.

---

## 3. التصميم البنيوي للكود: الفئات والواجهات والأنماط (Structural Code Design)

### 3.1 مخطط الفئات (Mermaid `classDiagram`)

```mermaid
classDiagram
    direction TB

    class CleaningTriggerProtocol {
        <<Protocol>>
        +trigger_operation_cleaning(operation_id: UUID, trigger_source: TriggerSource) OperationCleaningSummary | None
    }

    class CleaningRepositoryProtocol {
        <<Protocol>>
        +check_readiness() bool
        +get_worker_concurrency_limit(setting_key: str) int
        +try_acquire_reconciliation_sweep_lock() bool
        +release_reconciliation_sweep_lock() None
        +try_acquire_operation_lock(operation_id: UUID) bool
        +release_operation_lock(operation_id: UUID) None
        +find_unprocessed_or_stalled_operations(grace_period_seconds: int, limit: int) list~UUID~
        +claim_next_records(operation_id: UUID, limit: int, lease_seconds: int) list~ClaimedRawRecord~
        +renew_lease(raw_grant_detail_id: UUID, claim_token: UUID, fencing_version: int, lease_seconds: int) bool
        +load_reference_snapshot() ReferenceDataSnapshot
        +finalize_opportunity_atomic(cmd: FinalizeOpportunityCommand) FinalizationReceipt
        +finalize_failure_atomic(cmd: FinalizeFailureCommand) FinalizationReceipt
        +get_operation_progress(operation_id: UUID) OperationCleaningProgress
        +find_existing_result(raw_grant_detail_id: UUID) ExistingResultSummary | None
    }

    class ReconciliationSchedulerService {
        -repo: CleaningRepositoryProtocol
        -breaker: CircuitBreakerService
        -orchestrator: CleaningTriggerProtocol
        -interval_seconds: int
        -grace_period_seconds: int
        -max_operations_per_sweep: int
        -stop_event: Event
        +start() None
        +stop() None
        +run_reconciliation_cycle() ReconciliationSweepReport
    }

    class CleaningOrchestratorService {
        -repo: CleaningRepositoryProtocol
        -breaker: CircuitBreakerService
        -classifier: PayloadClassifierService
        -normalizer: ContentNormalizerService
        -matcher: ReferenceMatcherService
        -quality_gate: QualityGateService
        -completion_notifier: OperationCompletionNotifierProtocol
        +trigger_operation_cleaning(operation_id: UUID, trigger_source: TriggerSource) OperationCleaningSummary | None
        -_process_claimed_record(record: ClaimedRawRecord, snapshot: ReferenceDataSnapshot, cancel_event: Event) None
        -_run_heartbeat_loop(record: ClaimedRawRecord, lost_event: Event, cancel_event: Event) None
        -_finalize_with_transient_retry(record: ClaimedRawRecord, payload: FinalizationPayload) FinalizationReceipt
    }

    class CircuitBreakerService {
        -state: CircuitState
        -failure_count: int
        -failure_threshold: int
        -recovery_timeout_seconds: int
        -opened_at: datetime | None
        +ensure_ready(readiness_fn: Callable) None
        +record_success() None
        +record_failure(error: Exception) None
        +is_open() bool
    }

    class PayloadClassifierService {
        -max_payload_bytes: int
        -max_json_depth: int
        +classify_and_map(raw_payload: dict | str | None, metadata: RawRecordMetadata) Phase2Assessment
        -_validate_payload_limits(raw_payload: dict | str | None) dict
        -_validate_contract_v1(data: dict) RawOpportunityPayloadV1
        -_resolve_application_url(data: RawOpportunityPayloadV1) ApplicationUrlDecision
    }

    class ContentNormalizerService {
        +normalize(assessment: Phase2Assessment) NormalizedOpportunityDraft
        +normalize_plain_text(value: str) TextNormalizationResult
        +parse_iso_deadline(raw_value: str) DateNormalizationResult
        +parse_funding(raw_amount: Decimal | str | None, raw_currency: str | None, raw_desc: str | None) FundingNormalizationResult
    }

    class EntityMatcherStrategy {
        <<Protocol>>
        +entity_type: str
        +match(raw_value: str, snapshot: ReferenceDataSnapshot) EntityMatchResult
    }

    class ReferenceMatcherService {
        -strategies: dict~str, EntityMatcherStrategy~
        +match_all(draft: NormalizedOpportunityDraft, snapshot: ReferenceDataSnapshot) MatchedOpportunityDraft
    }

    class QualityGateService {
        +evaluate(matched: MatchedOpportunityDraft, assessment: Phase2Assessment) ValidatedOpportunityBundle
        -_evaluate_field_rules(matched: MatchedOpportunityDraft) list~FieldDiagnostic~
        -_compute_content_hash(bundle: MatchedOpportunityDraft) str | None
    }

    class CleaningRepository {
        -prisma_client: Prisma
        +check_readiness() bool
        +get_worker_concurrency_limit(setting_key: str) int
        +try_acquire_reconciliation_sweep_lock() bool
        +release_reconciliation_sweep_lock() None
        +try_acquire_operation_lock(operation_id: UUID) bool
        +release_operation_lock(operation_id: UUID) None
        +find_unprocessed_or_stalled_operations(grace_period_seconds: int, limit: int) list~UUID~
        +claim_next_records(operation_id: UUID, limit: int, lease_seconds: int) list~ClaimedRawRecord~
        +renew_lease(raw_grant_detail_id: UUID, claim_token: UUID, fencing_version: int, lease_seconds: int) bool
        +load_reference_snapshot() ReferenceDataSnapshot
        +finalize_opportunity_atomic(cmd: FinalizeOpportunityCommand) FinalizationReceipt
        +finalize_failure_atomic(cmd: FinalizeFailureCommand) FinalizationReceipt
        +get_operation_progress(operation_id: UUID) OperationCleaningProgress
        +find_existing_result(raw_grant_detail_id: UUID) ExistingResultSummary | None
    }

    CleaningOrchestratorService ..|> CleaningTriggerProtocol : implements
    CleaningRepository ..|> CleaningRepositoryProtocol : implements
    ReconciliationSchedulerService --> CleaningRepositoryProtocol : sweeps via
    ReconciliationSchedulerService --> CircuitBreakerService : gates via
    ReconciliationSchedulerService --> CleaningTriggerProtocol : dispatches to
    CleaningOrchestratorService --> CleaningRepositoryProtocol : injects
    CleaningOrchestratorService --> CircuitBreakerService : uses
    CleaningOrchestratorService --> PayloadClassifierService : Phase 2
    CleaningOrchestratorService --> ContentNormalizerService : Phase 3a
    CleaningOrchestratorService --> ReferenceMatcherService : Phase 3b
    CleaningOrchestratorService --> QualityGateService : Phase 4
    ReferenceMatcherService o-- EntityMatcherStrategy : composes
```

### 3.2 الأنماط التصميمية المعتمدة (Design Patterns)

| النمط (Pattern) | المكون المطبق فيه | المشكلة التي يعالجها في هذه الميزة |
| --- | --- | --- |
| **Pipeline / Staged Orchestration** | `CleaningOrchestratorService` | عزل المراحل (2 → 3أ → 3ب → 4 → 5) في الذاكرة مع إنهاء فوري لحالات `INVALID` وتقليل التعقيد المعرفي (Cognitive Complexity $\le 15$ وفق SonarQube). |
| **Periodic Reconciliation / Sweeper** | `ReconciliationSchedulerService` | التقاط الدفعات المكتملة التي فُقدت إشارة بدئها (مثلاً بسبب انقطاع DB عند انتهاء الكشط) كل 30 دقيقة دون إضافة Message Broker. |
| **Cooperative Distributed Lock (Advisory Locks)** | `CleaningRepository` (`try_acquire_reconciliation_sweep_lock`, `try_acquire_operation_lock`) | منع تشغيل دورتي cron متزامنتين عبر أكثر من نسخة تطبيق، ومنع سباق التزامن بين `ScraperService` والـ cron على نفس `operation_id`. |
| **Dependency Inversion (Protocols)** | `CleaningRepositoryProtocol`, `CleaningTriggerProtocol` | منع أي اعتماد مباشر بين `scraping` و`cleaning` وبين منطق التنظيف وPrisma Client، ما يضمن اختبارات وحدة حتمية سريعة (بدون DB). |
| **Strategy Pattern** | `ReferenceMatcherService` + `EntityMatcherStrategy` | فصل قواعد المطابقة المحافظة لكل نوع كيان (`Institution`، `Country`، `City`، `Major`، `EducationLevel`، `OpportunityType`، `SpecialStatus`) دون تضخم شروط `if/elif`. |
| **Repository Pattern** | `CleaningRepository` | حصر جميع استعلامات Prisma وRaw SQL الذرية (`SELECT ... FOR UPDATE SKIP LOCKED` و`pg_try_advisory_lock`) وعمليات المعاملات في طبقة البيانات فقط (`NFR-3.5`, `NFR-5.4`). |
| **Circuit Breaker** | `CircuitBreakerService` | إيقاف عمليات `claim` ودورات الـ `reconciliation` فوراً عند تعذر جاهزية PostgreSQL (`ADR 0002`). |
| **Fencing Token + Renewable Lease** | `CleaningRepository` + `_run_heartbeat_loop` | منع عامل قديم (stale worker) فقد ملكية الـ lease من تنفيذ `COMMIT` متأخر يكتب فوق نتائج عامل جديد. |

---

## 4. مخطط قاعدة البيانات الفيزيائي وخطة الترحيل (Physical Database Schema & Migration Plan)

> **تنبيه ملكية المخطط (`ADR 0003`):** الجداول والفهارس أدناه تمثل **مواصفة طلب التغيير (PR Spec)** الموجهة إلى **مستودع قاعدة البيانات المركزي**. لا تُنفذ أي عملية DDL أو `prisma migrate` من داخل `Afaq-AI-Service`. راجع `living_artifacts/database/central_db_pr_schema_delta.prisma` و`central_db_migration_draft.sql` للنص الكامل القابل للتنفيذ.

### 4.1 الجداول والأعمدة والقيود الفيزيائية

#### أ) جدول `opportunity_cleaning_states` (`[New]` في المستودع المركزي)
يحتفظ بحالة المعالجة والـ lease ورمز الـ fencing دون تعديل `raw_grant_details`.

| العمود | النوع الفيزيائي (PostgreSQL) | القيود والقيمة الافتراضية | الغرض |
| --- | --- | --- | --- |
| `id` | `UUID` | `PK`, `DEFAULT gen_random_uuid()` | المعرّف الأساسي |
| `raw_grant_detail_id` | `UUID` | `NOT NULL`, `UNIQUE`, `FK → raw_grant_details(id) ON DELETE RESTRICT` | ربط 1:1 بالسجل الخام |
| `processing_status` | `cleaning_processing_status` (`ENUM`) | `NOT NULL`, `DEFAULT 'PENDING'` (`PENDING`, `PROCESSING`, `COMPLETED`, `FAILED`) | دورة حياة التنفيذ |
| `input_classification` | `input_classification` (`ENUM`) | `NULL` (`COMPLETE`, `INCOMPLETE`, `INVALID`) | نتيجة تصنيف المرحلة 2 |
| `missing_fields` | `TEXT[]` | `NOT NULL`, `DEFAULT '{}'` | مسارات الحقول المفقودة |
| `classification_diagnostics` | `JSONB` | `NULL` | أسباب التصنيف المنقحة |
| `retry_count` | `INTEGER` | `NOT NULL`, `DEFAULT 0`, `CHECK (retry_count >= 0)` | عداد محاولات التنفيذ الفعلية |
| `max_retries` | `INTEGER` | `NOT NULL`, `DEFAULT 3`, `CHECK (max_retries > 0)` | سقف إعادة المحاولة |
| `claim_token` | `UUID` | `NULL` | رمز عشوائي فريد لكل claim لمنع stale writes |
| `fencing_version` | `BIGINT` | `NOT NULL`, `DEFAULT 0` | عداد رتيب يزداد مع كل claim/reclaim (CAS) |
| `lease_owner` | `VARCHAR(128)` | `NULL` | معرّف مثيل الخدمة / العامل (للتدقيق فقط) |
| `lease_expires_at` | `TIMESTAMPTZ(6)` | `NULL` | وقت انتهاء الحجز (الافتراضي +5 دقائق) |
| `heartbeat_at` | `TIMESTAMPTZ(6)` | `NULL` | آخر تجديد ناجح للـ lease |
| `last_error_code` | `VARCHAR(64)` | `NULL` | رمز آخر خطأ تشغيلي |
| `last_error_message` | `VARCHAR(512)` | `NULL` | رسالة خطأ منقحة بلا payload خام |
| `assessed_at` | `TIMESTAMPTZ(6)` | `NULL` | وقت تصنيف المرحلة 2 |
| `started_at` | `TIMESTAMPTZ(6)` | `NULL` | بداية آخر محاولة تنفيذ |
| `completed_at` | `TIMESTAMPTZ(6)` | `NULL` | وقت التثبيت النهائي |
| `created_at` / `updated_at` | `TIMESTAMPTZ(6)` | `NOT NULL`, `DEFAULT NOW()` | طوابع التدقيق |

#### ب) جدول `opportunities` (`[Modified]` والاسم النهائي المعتمد)
يمثل السجل المعياري لحالتي `COMPLETE` و`INCOMPLETE` فقط (لا يُنشأ صف لحالة `INVALID`/`FAILURE`).

| العمود | النوع الفيزيائي | القيود والقيمة الافتراضية | الغرض |
| --- | --- | --- | --- |
| `id` | `UUID` | `PK`, `DEFAULT gen_random_uuid()` | معرّف الفرصة |
| `raw_grant_detail_id` | `UUID` | `NOT NULL`, `UNIQUE`, `FK → raw_grant_details(id)` | منع التكرار وضمان provenance |
| `source_id` | `UUID` | `NOT NULL`, `FK → sources(id)` | مصدر الفرصة |
| `opportunity_group_id` | `UUID` | `NULL` | تجميع نسخ اللغات دون دمج نصي |
| `language_id` | `UUID` | `NULL`, `FK → languages_master(id)` | لغة المحتوى (`NULL` إذا كانت غير معروفة) |
| `provider_institution_id` | `UUID` | `NULL`, `FK → institutions(id)` | الجهة المقدمة عند المطابقة الموثوقة فقط |
| `opportunity_type_id` | `UUID` | `NULL`, `FK → opportunity_types(id)` | نوع الفرصة |
| `title` | `TEXT` | `NULL` (يسمح بـ `NULL` لتمثيل `INCOMPLETE` دون placeholders) | عنوان الفرصة (plain text) |
| `description` | `TEXT` | `NULL` | الوصف (plain text خالٍ من HTML/CSS) |
| `eligibility_text` | `TEXT` | `NULL` | نص الأهلية المنظف |
| `application_url` | `TEXT` | `NULL` | رابط التقديم المعتمد وفق أسبقية العقد |
| `source_url` | `TEXT` | `NOT NULL` | رابط المصدر الأصلي |
| `funding_amount` | `DECIMAL(18,2)` | `NULL`, `CHECK (funding_amount IS NULL OR funding_amount >= 0)` | مبلغ التمويل عند وضوحه فقط |
| `funding_currency_code` | `CHAR(3)` | `NULL`, `CHECK (funding_currency_code ~ '^[A-Z]{3}$')` | رمز ISO 4217 عند وضوحه فقط |
| `funding_description` | `TEXT` | `NULL` | وصف التمويل النصي |
| `deadline` | `TIMESTAMPTZ(6)` | `NULL` | الموعد النهائي بـ UTC عند وضوح المنطقة الزمنية |
| `is_remote` | `BOOLEAN` | `NULL` | إشارة الفرصة عن بعد عند توفر دليل |
| `cleaning_status` | `opportunity_cleaning_status` (`ENUM`) | `NOT NULL` (`COMPLETE`, `INCOMPLETE`) | حالة اكتمال التنظيف |
| `publication_status` | `opportunity_publication_status` (`ENUM`) | `NOT NULL`, `DEFAULT 'DRAFT'` (`DRAFT`, `PUBLISHED`, `ARCHIVED`) | دورة حياة النشر المستقلة |
| `is_human_reviewed` | `BOOLEAN` | `NOT NULL`, `DEFAULT FALSE` | حماية تعديلات المراجعة البشرية من الاستبدال الصامت (`FR-5.2`) |
| `reviewed_by` / `reviewed_at` | `UUID` / `TIMESTAMPTZ(6)` | `NULL` | هوية المراجع ووقت المراجعة؛ يسجل التغيير في `change_log` القائم باستخدام `table_name`, `record_id`, `action`, `old_data`, `new_data`, `changed_by`, `changed_at` |
| `content_hash` | `VARCHAR(64)` | `NULL` (SHA-256، مفهرس غير فريد مبدئياً لتفادي إسقاط السجلات عند التصادم `FR-5.4`) | بصمة deduplication إضافية |
| `created_at` / `updated_at` | `TIMESTAMPTZ(6)` | `NOT NULL`, `DEFAULT NOW()` | طوابع التدقيق |

#### ج) جدول `cleaning_results` (`[New]` في المستودع المركزي)
صف نهائي واحد بالضبط لكل `RawGrantDetail`. يُشتق اكتمال `ScrapeOperation` من مطابقة عدد صفوف `cleaning_results` مع عدد صفوف `raw_grant_details` لنفس `operation_id`.

| العمود | النوع الفيزيائي | القيود والقيمة الافتراضية | الغرض |
| --- | --- | --- | --- |
| `id` | `UUID` | `PK`, `DEFAULT gen_random_uuid()` | معرّف النتيجة |
| `raw_grant_detail_id` | `UUID` | `NOT NULL`, `UNIQUE`, `FK → raw_grant_details(id)` | ضمان idempotency ونتيجة نهائية واحدة للسجل |
| `completed_opportunity_id` | `UUID` | `NULL`, `FK → opportunities(id)` | مرجع الفرصة في `COMPLETE`/`INCOMPLETE`، و`NULL` في `FAILURE` |
| `outcome` | `cleaning_result_outcome` (`ENUM`) | `NOT NULL` (`COMPLETE`, `INCOMPLETE`, `FAILURE`) | النتيجة النهائية |
| `input_contract_version` | `VARCHAR(50)` | `NULL` | إصدار عقد الإدخال (`"1.0"` أو `NULL` عند غيابه) |
| `failure_stage` | `VARCHAR(32)` | `NULL` (`PHASE_1`..`PHASE_5`) | المرحلة التي وقع فيها الفشل |
| `failure_code` | `VARCHAR(64)` | `NULL` | رمز خطأ ثابت من كتالوج الأخطاء |
| `error_reasons` | `JSONB` | `NULL` | مصفوفة أسباب منظمة وآمنة |
| `diagnostics` | `JSONB` | `NULL` | ملخص التطبيع والمطابقة (بلا payload كامل) |
| `completed_at` | `TIMESTAMPTZ(6)` | `NOT NULL` | وقت التثبيت |
| `created_at` | `TIMESTAMPTZ(6)` | `NOT NULL`, `DEFAULT NOW()` | وقت الإنشاء |

**قيد اتساق إلزامي (`CHECK`):**
```sql
CONSTRAINT chk_cleaning_results_outcome_opportunity CHECK (
  (outcome = 'FAILURE' AND completed_opportunity_id IS NULL)
  OR
  (outcome IN ('COMPLETE', 'INCOMPLETE') AND completed_opportunity_id IS NOT NULL)
)
```

#### د) جداول الربط المرجعية (Junction Tables — `[New]` في المستودع المركزي)
جميعها بمفتاح أساسي مركب `(opportunity_id, <ref>_id)` مع `ON DELETE CASCADE` من جهة `opportunities(id)` و`ON DELETE RESTRICT` من جهة جدول المرجع:
- `opportunity_countries(opportunity_id, country_id)` → `countries(id)`
- `opportunity_cities(opportunity_id, city_id)` → `cities(id)`
- `opportunity_education_levels(opportunity_id, education_level_id)` → `education_levels(id)`
- `opportunity_majors(opportunity_id, major_id)` → `majors(id)`
- `opportunity_special_statuses(opportunity_id, special_status_id)` → `special_statuses(id)`
- `opportunity_types(id, code UNIQUE, name_en, name_ar, is_active)` [TBD - Confirm in Codebase]

### 4.2 استراتيجية الفهارس (Indexing Strategy)

| الفهرس | الجدول | التعريف | نمط الاستعلام المخدوم |
| --- | --- | --- | --- |
| `idx_ocs_claim_eligible` | `opportunity_cleaning_states` | `(processing_status, lease_expires_at) WHERE processing_status IN ('PENDING', 'PROCESSING')` | استعلام الحجز الذري (`SKIP LOCKED`) وفحص وجود leases نشطة في مهمة الـ 30 دقيقة |
| `idx_ocs_classification` | `opportunity_cleaning_states` | `(input_classification)` | تقارير جودة المدخلات (`COMPLETE`/`INCOMPLETE`/`INVALID`) |
| `idx_so_completed_reconciliation` | `scrape_operations` | `(status, completed_at) WHERE status IN ('completed', 'partial')` | تسريع فحص مهمة الـ 30 دقيقة لعمليات `completed` و`partial` التي تجاوزت فترة السماح (`grace_period`) |
| `idx_rgd_operation_id` | `raw_grant_details` | `(operation_id)` [TBD - Confirm in Codebase] | تجميع دفعة `operation_id` وحساب التقدم وفحص `Reconciliation Scan` |
| `idx_cr_outcome_raw` | `cleaning_results` | `(outcome, raw_grant_detail_id)` | احتساب أعداد `COMPLETE`/`INCOMPLETE`/`FAILURE` لكل عملية |
| `idx_opp_source_pub` | `opportunities` | `(source_id, publication_status)` | استهلاك الفرص اللاحق حسب المصدر وحالة النشر |
| `idx_opp_group_id` | `opportunities` | `(opportunity_group_id) WHERE opportunity_group_id IS NOT NULL` | ربط النسخ متعددة اللغات للفرصة نفسها |
| `idx_opp_content_hash` | `opportunities` | `(content_hash) WHERE content_hash IS NOT NULL` | كشف التشابه/التكرار الإضافي دون حجب الحفظ |

### 4.3 خطة الترحيل دون توقف (Zero-Downtime Migration Steps)
1. **مرحلة التطوير (قاعدة الاختبار المعزولة فقط):** تقديم PR لملفي `central_db_pr_schema_delta.prisma` و`central_db_migration_draft.sql` في مستودع قاعدة البيانات المركزي بعد التحقق من خط الأساس (`ADR 0001`). تطبيق migration تزايدي (`ADDITIVE ONLY`) عبر CI المستودع المركزي ونشر حزمة Prisma Client الجديدة.
2. **ترقية عقد الإدخال (`Expand`):** نشر تحديث `RawOpportunityPayload` في `src/modules/scraping/` لإصدار `schema_version: "1.0"`، مع إبقاء `CleaningOrchestratorService` و`ReconciliationSchedulerService` معطّلين حتى تنتهي عمليات الكشط الجارية بالعقد القديم.
3. **توحيد الإنتاج (`Production Cutover`):** عند الجاهزية للإنتاج، ينفذ مالك قاعدة البيانات المركزي مراجعة شاملة لـ canonical schema، واختبار backup/restore، وتطبيق migrations تزايدية (`CREATE TABLE IF NOT EXISTS`, `CREATE INDEX CONCURRENTLY` عند الحاجة على الجداول الكبيرة) دون حذف أي أعمدة قديمة (`Expand-and-Contract`).
4. **التراجع الآمن (Rollback Safety):** عند حدوث خلل، يُوقف تفعيل `CleaningOrchestratorService` و`ReconciliationSchedulerService` أولاً مع الاحتفاظ بكافة صفوف `opportunities` و`cleaning_results` و`raw_grant_details`. يُمنع تنفيذ أي `DROP TABLE` أو down-migration مدمر بعد الإنتاج.

---

## 5. عقود الواجهات والأحداث التفصيلية (Granular API and Event Contracts)

لا يُضاف أي HTTP endpoint عام جديد في Feature 3 (`HLD §4`). تتكون العقود من 4 عقود داخلية صارمة:

### 5.1 عقد الإدخال: `RawOpportunityPayload` v1.0
- **المصدر:** `raw_grant_details.raw_payload` (JSONB). أما `final_application_url` و`link_verification_status` فهما عمودان منفصلان في `raw_grant_details`.
- **الحدود الصارمة:** الحجم الأقصى `5,242,880` بايت (5 MB)، وعمق التداخل الأقصى `MAX_JSON_DEPTH = 10`، والحد الأقصى لطول الحقل النصي الواحد `200,000` حرف.
- **سياسة التحقق:** `extra="forbid"` (رفض الحقول غير المعرّفة في الإصدار `1.0` كـ `ERR_CLEANING_UNKNOWN_FIELDS` مع الإبقاء على `raw_payload` الأصلي دون تعديل).
- **عينة مختصرة (العقد الكامل في `living_artifacts/contracts/raw_opportunity_payload_v1.0.schema.json`):**

```json
{
  "schema_version": "1.0",
  "source_url": "https://example.edu/scholarships/stem-2027",
  "title": "STEM Excellence Fellowship 2027",
  "description": "<p>Full tuition &amp; stipend for graduate students.</p>",
  "provider_institution_name": "Example University",
  "opportunity_type_raw": "Scholarship",
  "eligibility_text": "Open to international applicants with BSc.",
  "application_url_candidate": "https://apply.example.edu/stem",
  "funding_amount_raw": "25000",
  "funding_currency_raw": "USD",
  "funding_description": "Annual stipend plus tuition waiver",
  "deadline_raw": "2027-03-15T23:59:00Z",
  "is_remote": false,
  "eligible_countries": ["Jordan", "Palestine"],
  "study_locations": ["London"],
  "education_levels": ["Master"],
  "majors": ["Computer Science"],
  "special_statuses": []
}
```

> **أسبقية رابط التقديم (قرار IMPL-002):** `final_application_url` عمود في `raw_grant_details` ويُقبل كـ `application_url` فقط عندما تكون قيمة عمود `link_verification_status` هي `"valid"`. في غير ذلك لا يُعتمد `application_url_candidate` للنشر ويُصنّف السجل `INCOMPLETE` للمراجعة البشرية.

### 5.2 العقود الداخلية للتشغيل والجدولة الدورية والاكتمال
- **`InternalCleaningInvocation`:** استدعاء داخلي غير متزامن عبر `CleaningTriggerProtocol.trigger_operation_cleaning(operation_id: UUID, trigger_source: TriggerSource)` سواء من `SCRAPE_COMPLETION_HOOK` بعد `COMMIT` عملية `ScrapeOperation` بحالة `completed` أو `partial`، أو من `RECONCILIATION_SCAN`.
- **`ReconciliationSweepContract` (مهمة الـ 30 دقيقة):** دورة فحص مجدولة كل `1800` ثانية (30 دقيقة) عبر `ReconciliationSchedulerService.run_reconciliation_cycle()`، تتعامل مع عمليات `completed` و`partial` فقط، وتستثني الدفعات التي لم تتجاوز فترة السماح (`grace_period_seconds = 120`، بحد أقصى `max_operations_per_sweep = 20`) وتستثني أي دفعة تملك `lease` نشطة، ومحمية بقفل `pg_try_advisory_lock` لمنع تداخل النسخ المتعددة.
- **`OperationCleaningCompletedEvent`:** إشارة على مستوى التطبيق (`OperationCompletionNotifierProtocol`) تصدر فقط عندما يتحقق `total_raw_records == (complete_count + incomplete_count + failure_count)`، وتحتوي: `operation_id`، `total_raw_records`، `complete_count`، `incomplete_count`، `failure_count`، `completed_at`. (العقد التفصيلي في `living_artifacts/contracts/internal_cleaning_contracts.yaml`).

### 5.3 كتالوج الأخطاء المخصص (Custom Domain Error Catalog)

| رمز الخطأ (`Error Code`) | المرحلة | النوع / قابلية الإعادة | نتيجة `cleaning_results` | السلوك التشغيلي |
| --- | --- | --- | --- | --- |
| `ERR_CLEANING_PAYLOAD_INVALID_JSON` | `PHASE_2` | خطأ محتوى (غير قابل للإعادة) | `FAILURE` | تسجيل السبب المنقح وتجاوز المراحل 3–4 |
| `ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED` | `PHASE_2` | خطأ محتوى (غير قابل للإعادة) | `FAILURE` | رفض فوري قبل التحليل عند تجاوز 5 MB |
| `ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED` | `PHASE_2` | خطأ محتوى (غير قابل للإعادة) | `FAILURE` | رفض فوري لمنع استنزاف الذاكرة |
| `ERR_CLEANING_CONTRACT_VERSION_MISSING` | `PHASE_2` | خطأ محتوى (غير قابل للإعادة) | `FAILURE` | غياب `schema_version`؛ لا يُستنتج الإصدار |
| `ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED` | `PHASE_2` | خطأ محتوى (غير قابل للإعادة) | `FAILURE` | إصدار غير `"1.0"`؛ يُحفظ `raw_payload` كما هو |
| `ERR_CLEANING_UNKNOWN_FIELDS` | `PHASE_2` | خطأ محتوى (غير قابل للإعادة) | `FAILURE` | مفاتيح خارج العقد `1.0`؛ لا تُفسر بصمت |
| `ERR_CLEANING_TYPE_MISMATCH` | `PHASE_2` | خطأ محتوى (غير قابل للإعادة) | `FAILURE` | نوع حقل يخالف العقد (مثلاً قائمة بدل نص) |
| `ERR_CLEANING_MISSING_SOURCE_URL` | `PHASE_2` | خطأ محتوى (غير قابل للإعادة) | `FAILURE` | مخالفة بنيوية لغياب `source_url` (`FR-2.7`) |
| `ERR_CLEANING_CORE_CONTENT_INVALID` | `PHASE_2` | خطأ محتوى (غير قابل للإعادة) | `FAILURE` | غياب المحتوى أو الجهة أو طولهما $\le 2$ بعد trimming (`FR-2.2`) |
| `ERR_CLEANING_ALIAS_CONFLICT` | `PHASE_2` | خطأ محتوى (غير قابل للإعادة) | `FAILURE` | تعارض قيم aliases معتمدة للمفهوم نفسه (`FR-2.9`) |
| `ERR_CLEANING_CRITICAL_FIELD_DEGRADED` | `PHASE_3` / `PHASE_4` | نقص محتوى (لا يوقف الحفظ) | `INCOMPLETE` | خفض التصنيف إلى `INCOMPLETE` وإحالة للمراجعة البشرية |
| `ERR_CLEANING_OPERATION_ALREADY_ACTIVE` | `PHASE_1` / `RECONCILE` | تخطٍّ وقائي (غير خطأ) | لا كتابة | تخطي الدفعة بصمت وتسجيل metric لأن مثيلاً آخر يعالجها حالياً |
| `ERR_CLEANING_RECONCILE_SWEEP_LOCKED` | `RECONCILE` | تخطٍّ وقائي (غير خطأ) | لا كتابة | تخطي دورة الـ 30 دقيقة لأن نسخة تطبيق أخرى تنفذ المسح حالياً |
| `ERR_CLEANING_STALE_CLAIM_TOKEN` | `PHASE_5` / `HEARTBEAT` | تعارض تزامن (غير قابل للكتابة) | لا كتابة | إيقاف العامل القديم فوراً والتخلص من مخرجات الذاكرة |
| `ERR_CLEANING_DB_UNAVAILABLE_CIRCUIT_OPEN` | `PHASE_1` / `RECONCILE` / `PHASE_5` | خطأ بنية تحتية (قابل للاستعادة) | لا كتابة | فتح الـ circuit breaker وإيقاف الحجز/المسح وإلغاء مهام الذاكرة دون زيادة `retry_count` |
| `ERR_CLEANING_TRANSIENT_TX_FAILURE` | `PHASE_5` | خطأ بنية تحتية (قابل لإعادة محدودة) | إعادة محاولة محدودة | rollback كامل؛ إعادة محاولة بـ exponential backoff + jitter |
| `ERR_CLEANING_REVIEWED_RECORD_PROTECTED` | `PHASE_5` | حماية تدقيق (غير قابل للاستبدال) | لا تعديل صامت | منع استبدال فرصة `is_human_reviewed = true` دون reset/revision صريح |

---

## 6. منطق الأعمال والخوارزميات وآلات الحالة (Business Logic, Algorithms, and State Machines)

### 6.1 آلة حالة معالجة السجل (`OpportunityCleaningState.processing_status`)

```mermaid
stateDiagram-v2
    [*] --> PENDING : "Upsert upon ScrapeOperation completion"
    PENDING --> PROCESSING : "Atomic Claim (SKIP LOCKED, retry_count < max_retries, no CleaningResult)"
    PROCESSING --> PROCESSING : "Heartbeat Renew (claim_token matches AND lease valid)"
    PROCESSING --> PROCESSING : "Atomic Reclaim by new worker (lease_expires_at < NOW AND retry_count < max_retries)"
    PROCESSING --> COMPLETED : "Atomic Finalize (outcome COMPLETE or INCOMPLETE, CAS claim_token)"
    PROCESSING --> FAILED : "Atomic Finalize (Phase 2 INVALID -> FAILURE OR retry_count >= max_retries)"
    FAILED --> PENDING : "Explicit Manual Reset Only (Not automatic)"
    COMPLETED --> [*]
```

**الانتقالات الممنوعة صراحةً:**
- يُمنع الانتقال التلقائي من `FAILED` إلى `PENDING` أو `PROCESSING` (`FR-1.2`, `ADR 0002`).
- يُمنع الانتقال من `COMPLETED` إلى `PROCESSING` دون إجراء إعادة مراجعة/revision صريح (`FR-5.2`).
- يُمنع أي انتقال إلى `COMPLETED` أو `FAILED` من عامل لا يطابق `claim_token` و`fencing_version` الحاليين.

### 6.2 آلة حالة قاطع الدائرة (`CircuitBreakerService`)

```mermaid
stateDiagram-v2
    [*] --> CLOSED
    CLOSED --> OPEN : "DB readiness check fails OR DB disconnect detected"
    OPEN --> HALF_OPEN : "recovery_timeout_seconds elapsed"
    HALF_OPEN --> CLOSED : "Readiness probe succeeds"
    HALF_OPEN --> OPEN : "Readiness probe fails"
```

### 6.3 الخوارزميات الأساسية (Pseudocode)

#### أ) خوارزمية مهمة المطابقة الدورية كل 30 دقيقة (`ReconciliationSchedulerService.run_reconciliation_cycle`)
تضمن هذه الخوارزمية اكتشاف الدفعات الفائتة أو المتوقفة دون لمس أي دفعة قيد المعالجة حالياً:

```text
FUNCTION run_reconciliation_cycle() -> ReconciliationSweepReport:
  1. TRY breaker.ensure_ready(repo.check_readiness)
     ON CleaningCircuitOpenError -> RETURN report(status="SKIPPED_DB_UNAVAILABLE")

  2. IF NOT repo.try_acquire_reconciliation_sweep_lock():
       RETURN report(status="SKIPPED_SWEEP_LOCKED")  # نسخة تطبيق أخرى تنفذ دورة الـ 30 دقيقة حالياً

  3. TRY:
       # الاستعلام يستثني تلقائياً:
       # (أ) الدفعات التي لم تتجاوز grace_period (120 ثانية بعد اكتمال الكشط)
       # (ب) أي دفعة يملك أي سجل فيها lease نشطة (PROCESSING AND lease_expires_at > NOW())
       candidate_op_ids = repo.find_unprocessed_or_stalled_operations(
           grace_period_seconds=120,
           limit=max_operations_per_sweep
       )
       dispatched = []
       skipped_active = []

       FOR EACH op_id IN candidate_op_ids:
         IF stop_event.is_set(): BREAK
         # CleaningOrchestratorService يتحقق بدوره من pg_try_advisory_lock(op_id)
         result = await orchestrator.trigger_operation_cleaning(op_id, trigger_source=RECONCILIATION_SCAN)
         IF result is None:
           skipped_active.append(op_id)
         ELSE:
           dispatched.append(op_id)

       RETURN report(status="COMPLETED", dispatched=dispatched, skipped_active=skipped_active)
     FINALLY:
       repo.release_reconciliation_sweep_lock()
```

#### ب) خوارزمية المرحلة 2: فحص العقد والتصنيف (`PayloadClassifierService.classify_and_map`)
```text
FUNCTION classify_and_map(raw_payload, metadata) -> Phase2Assessment:
  1. IF raw_payload is None OR byte_size(raw_payload) > 5_242_880:
       RETURN invalid(ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED or ERR_CLEANING_PAYLOAD_INVALID_JSON)
  2. IF json_depth(raw_payload) > MAX_JSON_DEPTH:
       RETURN invalid(ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED)
  3. IF "schema_version" NOT IN raw_payload:
       RETURN invalid(ERR_CLEANING_CONTRACT_VERSION_MISSING)
  4. IF raw_payload["schema_version"] != "1.0":
       RETURN invalid(ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED)
  5. parsed = validate_pydantic_strict_v1(raw_payload)  # extra="forbid", no type coercion
     ON ValidationError -> RETURN invalid(map_pydantic_error_code(err))
  6. IF is_blank_or_len_le_2(parsed.description) OR is_blank_or_len_le_2(parsed.provider_institution_name):
       RETURN invalid(ERR_CLEANING_CORE_CONTENT_INVALID)
  7. IF is_blank(parsed.source_url):
       RETURN invalid(ERR_CLEANING_MISSING_SOURCE_URL)
  8. missing_fields = []
     IF is_blank_or_len_le_2(parsed.title):
       missing_fields.append("title")
     app_url = resolve_application_url(parsed, metadata)  # final_application_url requires link_verification_status == "valid"
     IF app_url is None:
       missing_fields.append("application_url")
  9. classification = INCOMPLETE IF len(missing_fields) > 0 ELSE COMPLETE
  10. RETURN Phase2Assessment(classification, mapped_fields, missing_fields, contract_version="1.0")
```

#### ج) خوارزمية المرحلة 3ب: المطابقة المرجعية المحافظة (`ReferenceMatcherService.match_all`)
```text
FUNCTION match_entity(raw_value, reference_entries, threshold) -> EntityMatchResult:
  1. search_key = normalize_for_lookup(raw_value)  # lowercase, NFKC, strip diacritics/extra spaces
  2. exact_hits = [r FOR r IN reference_entries IF search_key == r.canonical_key OR search_key IN r.aliases]
  3. IF len(exact_hits) == 1:
       RETURN EntityMatchResult(status="matched", entity_id=exact_hits[0].id, confidence=1.0)
  4. IF len(exact_hits) > 1:
       RETURN EntityMatchResult(status="ambiguous", entity_id=None, candidates=exact_hits)
  5. scored = top_fuzzy_candidates(search_key, reference_entries)
  6. IF len(scored) >= 1 AND scored[0].score >= threshold AND (len(scored) == 1 OR scored[0].score - scored[1].score >= MARGIN):
       RETURN EntityMatchResult(status="matched", entity_id=scored[0].id, confidence=scored[0].score)
  7. RETURN EntityMatchResult(status="unmatched", entity_id=None, candidates=scored[:3])
```

#### د) خوارزمية المرحلة 4: بوابة الجودة وتثبيت الاكتمال (`QualityGateService.evaluate`)
```text
FUNCTION evaluate(matched_draft, phase2_assessment) -> ValidatedOpportunityBundle:
  1. diagnostics = collect_phase3_diagnostics(matched_draft)
  2. final_status = phase2_assessment.classification  # COMPLETE or INCOMPLETE
  3. FOR EACH field IN CRITICAL_FIELDS ("title", "description", "source_url", "provider_institution_name"):
       IF field degraded to None or invalid during Phase 3 normalization:
         final_status = INCOMPLETE
         diagnostics.append(FieldDiagnostic(field, "invalid", ERR_CLEANING_CRITICAL_FIELD_DEGRADED))
  4. FOR EACH field IN OPTIONAL_FIELDS ("deadline", "funding_amount", "funding_currency_code", "countries", "cities", ...):
       IF field violates schema constraint (e.g. negative amount, invalid ISO 4217):
         exclude field value from canonical draft (set None / omit FK)
         diagnostics.append(FieldDiagnostic(field, "invalid_excluded", reason))
  5. content_hash = sha256_canonical(matched_draft)
  6. RETURN ValidatedOpportunityBundle(cleaning_status=final_status, opportunity_data, relations, diagnostics, content_hash)
```

---

## 7. تدفق التنفيذ الداخلي (Internal Execution Flow — Sequence Diagram)

### 7.1 التدفق الرئيسي ومعالجة السجلات

```mermaid
sequenceDiagram
    autonumber
    participant Scraper as ScraperService
    participant Orch as CleaningOrchestratorService
    participant CB as CircuitBreakerService
    participant Repo as CleaningRepository
    participant DB as PostgreSQL
    participant P2 as PayloadClassifierService
    participant P3a as ContentNormalizerService
    participant P3b as ReferenceMatcherService
    participant P4 as QualityGateService

    Scraper->>DB: "COMMIT ScrapeOperation status = COMPLETED"
    Scraper->>Orch: "trigger_operation_cleaning(operation_id, SCRAPE_COMPLETION_HOOK)"
    Orch->>CB: "ensure_ready(repo.check_readiness)"
    CB->>Repo: "check_readiness()"
    Repo->>DB: "SELECT 1"
    alt DB Unavailable
        DB-->>Repo: "ConnectionError"
        Repo-->>CB: "False"
        CB-->>Orch: "raise CleaningCircuitOpenError (recovered later by 30m Cron)"
    else DB Ready
        DB-->>Repo: "1"
        Orch->>Repo: "try_acquire_operation_lock(operation_id)"
        Repo->>DB: "SELECT pg_try_advisory_lock(op_lock_key)"
        alt Operation Already Active on Another Worker/Trigger
            DB-->>Repo: "false"
            Repo-->>Orch: "False (skip safely, no duplicate run)"
        else Lock Acquired
            DB-->>Repo: "true"
            Orch->>Repo: "get_worker_concurrency_limit()"
            Orch->>Repo: "load_reference_snapshot()"
            Repo->>DB: "SELECT core reference tables (read-only)"
            DB-->>Orch: "ReferenceDataSnapshot"

            loop While eligible records exist for operation_id
                Orch->>CB: "ensure_ready(repo.check_readiness)"
                Orch->>Repo: "claim_next_records(operation_id, limit, lease=300s)"
                Repo->>DB: "TX: SELECT ... FOR UPDATE SKIP LOCKED + UPDATE claim_token, fencing_version"
                DB-->>Orch: "list[ClaimedRawRecord]"

                par Worker Pool (bounded by asyncio.Semaphore(worker_concurrency))
                    Orch->>P2: "classify_and_map(raw_payload, metadata)"
                    alt Classification == INVALID
                        P2-->>Orch: "Phase2Assessment(INVALID)"
                        Orch->>Repo: "finalize_failure_atomic(cmd)"
                        Repo->>DB: "TX: Verify claim_token -> INSERT cleaning_results(FAILURE) -> UPDATE state=FAILED"
                    else Classification in (COMPLETE, INCOMPLETE)
                        P2-->>Orch: "Phase2Assessment(COMPLETE | INCOMPLETE)"
                        Orch->>P3a: "normalize(assessment)"
                        P3a-->>Orch: "NormalizedOpportunityDraft"
                        Orch->>P3b: "match_all(draft, snapshot)"
                        P3b-->>Orch: "MatchedOpportunityDraft"
                        Orch->>P4: "evaluate(matched, assessment)"
                        P4-->>Orch: "ValidatedOpportunityBundle"
                        Orch->>Repo: "finalize_opportunity_atomic(cmd)"
                        alt Stale Claim Token (Lease Lost)
                            Repo->>DB: "TX: CAS check fails (0 rows)"
                            DB-->>Repo: "StaleClaim"
                            Repo-->>Orch: "raise CleaningClaimLostError (discard in-memory output)"
                        else Claim Valid
                            Repo->>DB: "TX: Verify CAS -> INSERT opportunities + junctions -> INSERT cleaning_results -> UPDATE state=COMPLETED"
                            DB-->>Orch: "FinalizationReceipt(COMMITTED)"
                        end
                    end
                end
            end

            Orch->>Repo: "get_operation_progress(operation_id)"
            Repo->>DB: "COUNT raw_grant_details vs cleaning_results"
            opt All raw records have terminal CleaningResult
                Orch-->>Scraper: "Emit OperationCleaningCompletedEvent (post-commit)"
            end
            Orch->>Repo: "release_operation_lock(operation_id)"
        end
    end
```

### 7.2 تدفق مهمة المطابقة الدورية كل 30 دقيقة (`ReconciliationSchedulerService`)

```mermaid
sequenceDiagram
    autonumber
    participant Cron as ReconciliationSchedulerService
    participant CB as CircuitBreakerService
    participant Repo as CleaningRepository
    participant DB as PostgreSQL
    participant Orch as CleaningOrchestratorService

    loop Every 30 minutes (1800s)
        Cron->>CB: "ensure_ready(repo.check_readiness)"
        alt DB Unavailable (Circuit Open)
            CB-->>Cron: "CleaningCircuitOpenError -> Skip cycle"
        else DB Ready
            Cron->>Repo: "try_acquire_reconciliation_sweep_lock()"
            Repo->>DB: "SELECT pg_try_advisory_lock(SWEEP_LOCK_KEY)"
            alt Another Replica Running Sweep
                DB-->>Repo: "false"
                Repo-->>Cron: "False -> Skip cycle"
            else Sweep Lock Acquired
                DB-->>Repo: "true"
                Cron->>Repo: "find_unprocessed_or_stalled_operations(grace=120s, limit)"
                Repo->>DB: "SELECT completed/partial ops past grace_period with pending/expired records AND NO active lease"
                DB-->>Repo: "list[UUID] candidate_op_ids"
                loop Each candidate op_id
                    Cron->>Orch: "trigger_operation_cleaning(op_id, RECONCILIATION_SCAN)"
                    Note over Orch,DB: "Acquires per-operation advisory lock; skips if active"
                end
                Cron->>Repo: "release_reconciliation_sweep_lock()"
            end
        end
    end
```

---

## 8. إدارة التزامن والمعاملات (Concurrency and Transaction Management)

### 8.1 حدود المعاملات (`BEGIN` / `COMMIT` / `ROLLBACK`)
يُمنع منعاً باتاً إبقاء معاملة قاعدة بيانات أو قفل صف مفتوحاً أثناء تنفيذ المراحل 2–4 في الذاكرة أو أثناء إرسال الإشعارات (`ADR 0002`، `FR-6.1`–`NFR-6.3`). تنقسم المعاملات إلى ثلاث معاملات قصيرة وحتمية فقط:

1. **معاملة الحجز/الاستعادة الذرية (`claim_next_records`):**
   - `BEGIN` (Isolation: `READ COMMITTED`)
   - إنشاء صفوف `opportunity_cleaning_states` الناقصة لسجلات `operation_id` بـ `INSERT ... ON CONFLICT DO NOTHING`.
   - تنفيذ `SELECT ocs.id, ocs.raw_grant_detail_id ... FROM opportunity_cleaning_states ocs JOIN raw_grant_details rgd ... WHERE rgd.operation_id = $1 AND NOT EXISTS (SELECT 1 FROM cleaning_results cr WHERE cr.raw_grant_detail_id = ocs.raw_grant_detail_id) AND ocs.retry_count < ocs.max_retries AND (ocs.processing_status = 'PENDING' OR (ocs.processing_status = 'PROCESSING' AND ocs.lease_expires_at < NOW())) ORDER BY ocs.created_at ASC LIMIT $2 FOR UPDATE OF ocs SKIP LOCKED`.
   - تحديث الصفوف المختارة: `processing_status = 'PROCESSING'`، `claim_token = gen_random_uuid()`، `fencing_version = fencing_version + 1`، `lease_owner = $worker_id`، `lease_expires_at = NOW() + INTERVAL '5 minutes'`، `heartbeat_at = NOW()`، `started_at = NOW()`.
   - `COMMIT` (مدة بالملي ثانية).
   - **ملاحظة `retry_count` (`ADR 0002 §8`):** يُزاد `retry_count` بمقدار `1` عند بدء التنفيذ الفعلي للمعالجة أو عند تثبيت فشل محاولة (وليس لمجرد تعطل عامل أثناء الحجز أو الإلغاء بسبب فقد الاتصال بقاعدة البيانات).

2. **معاملة تجديد الـ Lease (`renew_lease`):**
   - تُستدعى كل 60 ثانية بواسطة مهمة خلفية (`_run_heartbeat_loop`) لكل سجل نشط.
   - استعلام `UPDATE` ذري واحد (CAS):
```sql
     UPDATE opportunity_cleaning_states
     SET lease_expires_at = NOW() + INTERVAL '5 minutes',
         heartbeat_at = NOW(),
         updated_at = NOW()
     WHERE raw_grant_detail_id = $1
       AND processing_status = 'PROCESSING'
       AND claim_token = $2
       AND fencing_version = $3
       AND lease_expires_at > NOW()
     RETURNING id;
```
  - إذا لم يُرجع صفاً، يرفع `lost_event` لإيقاف المعالجة في الذاكرة فوراً.

3. **معاملة التثبيت الذري لكل سجل (`finalize_opportunity_atomic` / `finalize_failure_atomic`):**
   - `BEGIN`
   - **التحقق من الملكية (Fencing CAS):** قفل صف `opportunity_cleaning_states` بـ `SELECT ... FOR UPDATE` والتحقق من تطابق `claim_token` و`fencing_version` و`lease_expires_at > NOW()`. إذا فشل الشرط → `ROLLBACK` ورفع `CleaningClaimLostError`.
   - **فحص Idempotency وحماية المراجعة البشرية:** التحقق من عدم وجود صف مسبق في `cleaning_results` أو فرصة `is_human_reviewed = true` لنفس `raw_grant_detail_id`.
   - **الكتابة الذرية:**
     - في حالة `COMPLETE`/`INCOMPLETE`: `INSERT INTO opportunities (...)` + إدراج صفوف جداول الربط المرجعية (`opportunity_countries`، `opportunity_cities`، ...) + `INSERT INTO cleaning_results (...)` + تحديث `opportunity_cleaning_states` إلى `COMPLETED` وتصفير `claim_token` و`lease_expires_at`.
     - في حالة `FAILURE`: `INSERT INTO cleaning_results (outcome='FAILURE', completed_opportunity_id=NULL, ...)` + تحديث `opportunity_cleaning_states` إلى `FAILED` وتصفير `claim_token` و`lease_expires_at`.
   - `COMMIT` (وعند أي استثناء يتم `ROLLBACK` كامل للفرصة دون التأثير على بقية سجلات الدفعة).

### 8.2 حماية الدفعات قيد المعالجة من إعادة التشغيل بواسطة مهمة الـ 30 دقيقة (3-Layer Anti-Overlap Defense)
لمنع مهمة الـ 30 دقيقة (`ReconciliationSchedulerService`) من الظن بأن دفعةً جاريةً حالياً غيرُ معالجة وإعادة تشغيل التنظيف عليها، يفرض التصميم **ثلاث طبقات حماية متكاملة**:

1. **الطبقة الأولى — استعلام SQL يستثني أي دفعة ذات `lease` نشطة أو داخل فترة السماح (`Grace Period`):**
   لا يُرجِع الاستعلام `find_unprocessed_or_stalled_operations` أي عملية إلا إذا استوفت جميع الشروط معاً:
```sql
   SELECT so.id
   FROM scrape_operations so
   WHERE so.status IN ('completed', 'partial')
     -- (1) فترة سماح تمنع سباق التزامن لحظة انتهاء الكشط وقبل أول claim
     AND so.completed_at <= NOW() - ($1 * INTERVAL '1 second')
     -- (2) يوجد سجل خام واحد على الأقل مؤهل ولم يحصل على نتيجة نهائية بعد
     AND EXISTS (
         SELECT 1
         FROM raw_grant_details rgd
         LEFT JOIN cleaning_results cr
           ON cr.raw_grant_detail_id = rgd.id
         LEFT JOIN opportunity_cleaning_states ocs
           ON ocs.raw_grant_detail_id = rgd.id
         WHERE rgd.operation_id = so.id
           AND cr.id IS NULL
           AND (
               ocs.id IS NULL
               OR (ocs.processing_status = 'PENDING' AND ocs.retry_count < ocs.max_retries)
               OR (ocs.processing_status = 'PROCESSING' AND ocs.lease_expires_at < NOW() AND ocs.retry_count < ocs.max_retries)
           )
     )
     -- (3) الحماية الحاسمة: استبعاد الدفعة بالكامل إذا كان لأي سجل فيها lease نشطة حالياً
     AND NOT EXISTS (
         SELECT 1
         FROM raw_grant_details rgd_active
         JOIN opportunity_cleaning_states ocs_active
           ON ocs_active.raw_grant_detail_id = rgd_active.id
         WHERE rgd_active.operation_id = so.id
           AND ocs_active.processing_status = 'PROCESSING'
           AND ocs_active.lease_expires_at > NOW()
     )
   ORDER BY so.completed_at ASC
   LIMIT $2;
```
  - **كيف يمنع هذا إعادة تشغيل دفعة نشطة؟** ما دام أي worker يعمل على الدفعة، فإنه يجدد `lease_expires_at` كل دقيقة (لمدة 5 دقائق قادمة)، فيكون شرط `NOT EXISTS (... lease_expires_at > NOW())` محققاً بالرفض دائماً؛ ولن تلتقط مهمة الـ 30 دقيقة الدفعة إلا إذا لم يبدأ عليها أي worker بعد انقضاء `grace_period`، أو توقفت جميع workers وانتهت جميع leases الخاصة بها.

2. **الطبقة الثانية — أقفال PostgreSQL الاستشارية (`Advisory Locks`):**
   - **قفل دورة المسح (`pg_try_advisory_lock(RECONCILIATION_SWEEP_LOCK_KEY)`):** يضمن أن نسخة تطبيق واحدة فقط تنفذ دورة الـ 30 دقيقة في اللحظة نفسها.
   - **قفل مستوى الدفعة (`pg_try_advisory_lock(hashtextextended('cleaning_op:' || operation_id::text, 0))`):** يُكتسب في بداية `CleaningOrchestratorService.trigger_operation_cleaning` على جلسة مخصصة (خارج أي DB transaction) ويُحرر في `finally` (ويتحرر تلقائياً من PostgreSQL إذا انهار المثيل). إذا حاول `ScraperService` ومهمة الـ 30 دقيقة تشغيل الدفعة نفسها في الملي ثانية نفسها، ينجح أحدهما فقط ويتخطى الآخر بأمان (`ERR_CLEANING_OPERATION_ALREADY_ACTIVE`).

3. **الطبقة الثالثة — الحماية الذرية على مستوى السجل (`SKIP LOCKED` + Fencing + `UNIQUE`):**
   حتى لو سقطت الجلسة الحاملة لقفل العملية، يضمن `SELECT ... FOR UPDATE SKIP LOCKED` و`claim_token` + `fencing_version` و`UNIQUE(raw_grant_detail_id)` على `opportunities` و`cleaning_results` استحالة معالجة السجل نفسه مرتين أو إنشاء سجلات مكررة.

### 8.3 التحكم في التوازي (Concurrency Control)
- **تحديد التوازي:** قراءة `cleaning_worker_concurrency` من جدول `system_settings` عند بدء تشغيل التطبيق؛ القيمة الافتراضية `4` والنطاق `1–32`. تستخدم العمليات القيمة المحملة عبر `asyncio.Semaphore(limit)` طوال عمرها (`ADR 0002 §6`).

---

## 9. معالجة الاستثناءات والمرونة (Exception Handling and Resilience)

### 9.1 هرمية الاستثناءات (`src/modules/cleaning/exceptions.py`)

```text
CleaningError (Base)
├── CleaningContentError          # أخطاء محتوى/عقد (Phase 2) -> تسجل FAILURE في cleaning_results، لا إعادة محاولة
│   ├── PayloadValidationError
│   └── ContractVersionError
├── CleaningClaimLostError        # فقد ملكية lease/fencing -> إيقاف العامل فوراً، لا كتابة، لا زيادة retry_count
├── CleaningReviewedRecordError   # محاولة الكتابة فوق سجل is_human_reviewed=true -> منع الاستبدال الصامت
└── CleaningInfrastructureError   # أخطاء بنية تحتية/DB
    ├── CleaningCircuitOpenError  # فشل readiness -> إيقاف الحجوزات الجديدة ودورات الـ cron مؤقتاً
    ├── CleaningDbDisconnectError # انقطاع اتصال أثناء المعالجة -> إلغاء مهام الذاكرة فوراً بلا زيادة retry_count
    └── CleaningTransientTxError  # deadlock (40P01) / serialization (40001) -> إعادة محاولة finalization المحدودة
```

ترجمة أخطاء البنية التحتية: تُلتقط استثناءات `PrismaError` / `asyncpg` حصرياً داخل `CleaningRepository` وتُترجم إلى الاستثناءات أعلاه قبل مغادرة طبقة المستودع؛ لا تتسرب أي تفاصيل SQL أو قيم `raw_payload` إلى رسائل الأخطاء أو السجلات (`NFR-C.3`).

### 9.2 سياسات المرونة والاستعادة (Resilience Policies)
- **انقطاع قاعدة البيانات أثناء المعالجة (`ADR 0002 §10`):** عند رصد انقطاع اتصال من `heartbeat` أو `repository`، يُفعّل `cancel_event` لإلغاء جميع مهام الذاكرة الجارية فوراً (مع إعادة رفع `asyncio.CancelledError` بشكل سليم دون ابتلاعه)، ويُفتح `CircuitBreakerService`، ولا تُزاد `retry_count`. تُترك الـ leases لتنتهي وتُستعاد تلقائياً بعد نجاح `readiness check` عبر دورة الـ 30 دقيقة التالية.
- **مهمة الاستعادة الدورية (`ReconciliationSchedulerService` كل 30 دقيقة):**
  - تعمل كـ background asyncio task مرتبطة بـ FastAPI `lifespan` في `src/main.py` (أو يمكن استدعاء `run_reconciliation_cycle()` من مشغل cron خارجي مثل Kubernetes CronJob دون تغيير المنطق).
  - تحترم `CircuitBreakerService`: إذا كانت القاعدة غير جاهزة، تتخطى الدورة فوراً دون إغراق القاعدة.
  - عند إيقاف التطبيق (`SIGTERM`)، تُضبط `stop_event` وتُحرر الأقفال الاستشارية بنظافة دون ابتلاع `asyncio.CancelledError`.
- **إعادة محاولة `finalization` العابرة:** عند أخطاء PostgreSQL العابرة فقط (`40P01` deadlock، `40001` serialization failure، أو انقطاع شبكة عابر)، تُنفذ إعادة محاولة محدودة بحد أقصى `3` محاولات مع **Exponential Backoff + Full Jitter** (مثلاً `0.2s`، `0.4s`، `0.8s` + jitter) [TBD - Confirm in Codebase].
- **فقدان التأكيد بعد `COMMIT`:** عند حدوث timeout أثناء انتظار رد `COMMIT`، يستدعي العامل `repo.find_existing_result(raw_grant_detail_id)`؛ إذا وُجد الصف النهائي يُعامل السجل كمكتمل بأمان دون تكرار.
- **إعادة محاولة التسليم اللاحق (Post-Commit Delivery):** إذا فشل إشعار `OperationCleaningCompletedEvent` بعد `COMMIT`، لا تتراجع أي فرصة محفوظة، ويُعاد الإشعار بآلية retry مستقلة دون الإمساك بأي قفل أو lease (`NFR-6.3`).
- **الرصد والسجلات المنظمة (Structured Logging):** تُسجل الحقول التالية فقط: `operation_id`، `raw_grant_detail_id`، `source_id`، `input_contract_version`، `phase`، `outcome`، `failure_code`، `trigger_source` (`SCRAPE_COMPLETION_HOOK` | `RECONCILIATION_SCAN`)، `fencing_version` (وليس `claim_token` السري)، و`retry_count`. يُمنع تسجيل `raw_payload` أو أي بيانات شخصية.

---

## 10. استراتيجية الاختبار (Testing Strategy)

تُنظّم الاختبارات في `tests/unit/modules/cleaning/` و`tests/integration/modules/cleaning/` مع الالتزام الصارم بقاعدة **`ARCH-008`** (ممنوع تماماً وضع أي assertions على زمن التنفيذ أو latency في `pytest`؛ تُقاس الأداءات حصرياً عبر `k6`) وبمعيار `AGENT.md §4`. التفاصيل الكاملة في `living_artifacts/testing/test_scenarios_matrix.md`.

| الفئة | أمثلة السيناريوهات الحرجة | الموقع المستهدف |
| --- | --- | --- |
| **Happy Path** | تصنيف `COMPLETE`، تطبيع نص عربي/إنجليزي مختلط مع إزالة HTML/CSS وNFKC، مطابقة مرجعية فريدة فوق العتبة، حفظ ذري للفرصة والنتيجة، وإصدار `OperationCleaningCompletedEvent`. | `tests/unit/modules/cleaning/` & `tests/integration/modules/cleaning/` |
| **Boundary & Validation** | payload يتجاوز 5 MB، عمق JSON يتجاوز السقف، غياب `schema_version` أو إصدار `"2.0"`، حقول غير معروفة، `title` بطول حرفين بعد trimming (`INCOMPLETE`)، غياب `description`/`provider` (`INVALID`)، تاريخ ملتبس أو هجري، عملة مبهمة، وقيمة `"worldwide"` دون إنشاء FK دولة. | `tests/unit/modules/cleaning/` |
| **Concurrency & Fencing** | محاولة عاملين حجز السجل نفسه بالتزامن (`SKIP LOCKED` يسمح لواحد فقط)، انتهاء lease واستعادة عامل ثانٍ للسجل، رفض `finalize` من العامل الأول بسبب `ERR_CLEANING_STALE_CLAIM_TOKEN`، وتثبيت `cleaning_worker_concurrency` المحمّل عند بدء تشغيل التطبيق رغم تغيّر قيمة `system_settings` حتى إعادة التشغيل. | `tests/integration/modules/cleaning/test_atomic_claim_and_fencing.py` |
| **30m Reconciliation & Anti-Overlap** | التقاط دفعة `completed` أو `partial` انقطعت DB عند انتهائها بعد تجاوز `grace_period`، **عدم** التقاط دفعة ما زال لأحد سجلاتها `lease` نشطة (`PROCESSING` و`lease_expires_at > NOW()`)، عدم التقاط دفعة داخل `grace_period`، منع تداخل نسختين عبر `pg_try_advisory_lock`، وتخطي الدورة عند فتح `CircuitBreaker`. | `tests/unit/modules/cleaning/test_reconciliation_scheduler_service.py` & `tests/integration/modules/cleaning/test_operation_completion_and_reconciliation.py` |
| **Idempotency & Rollback** | فشل إدراج جدول ربط مرجعي يؤدي لـ `ROLLBACK` كامل للفرصة دون التأثير على بقية الدفعة، فقدان تأكيد `COMMIT` مع اكتشاف `cleaning_results` المسبق دون تكرار، ومنع الكتابة فوق سجل `is_human_reviewed = true`. | `tests/integration/modules/cleaning/test_finalization_idempotency_and_rollback.py` |

---

## ملحق: النقاط المفتوحة المؤجلة للتأكيد

1. تأكيد سياسة fallback للغة غير المعروفة وعلاقتها بـ `languages_master`.
2. مراجعة وجود `opportunity_types` في المخطط المركزي وتثبيت علاقاته عند دمج PR.
3. حسم آلية تشغيل مهمة الـ 30 دقيقة بين FastAPI `lifespan` ومشغّل Cron خارجي، مع بقاء السلوك والحدود المعتمدة كما هي.
4. مراجعة أن `match_scores.opportunity_id` يشير إلى `opportunities(id)` أثناء التكامل المركزي.
