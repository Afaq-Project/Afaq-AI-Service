---
id: 01M8KEX4MVH3R4V9BSTZ7Z8P2H
---
# مصفوفة سيناريوهات الاختبار التفصيلية — Feature 3: خدمة تنظيف البيانات

- **المرجع:** `Feature-3-Data-Cleaning-LLD.md` (§10)
- **ضوابط الجودة والاختبار (`AGENT.md §4` و`ARCH-008`):**
  - يُمنع منعاً باتاً وضع أي assertions على زمن التنفيذ أو latency في اختبارات `pytest` (`ARCH-008`).
  - يُمنع كتابة اختبارات boilerplate للتحقق من عمل Pydantic الأساسي أو القيم الافتراضية التافهة.
  - يجب أن تكون اختبارات الوحدة (`tests/unit/modules/cleaning/`) معزولة 100% في الذاكرة دون قاعدة بيانات أو شبكة.

---

## 1. اختبارات الوحدة (`tests/unit/modules/cleaning/`)

| المعرّف | الملف المستهدف | السيناريو | النتيجة المتوقعة |
| :--- | :--- | :--- | :--- |
| **UT-01** | `test_payload_classifier_service.py` | payload صالح بمطابقة كاملة للعقد `schema_version="1.0"` مع metadata `final_application_url` وحالة `link_verification_status="valid"` في `raw_grant_details` | تصنيف `COMPLETE`، قائمة `missing_fields` فارغة، وإرجاع الحقول المربوطة دون تعديل `raw_payload` |
| **UT-02** | `test_payload_classifier_service.py` | غياب `schema_version` أو وصول إصدار غير مدعوم (`"2.0"`) | تصنيف `INVALID` مع `ERR_CLEANING_CONTRACT_VERSION_MISSING` أو `ERR_CLEANING_CONTRACT_VERSION_UNSUPPORTED` |
| **UT-03** | `test_payload_classifier_service.py` | payload يتجاوز 5 MB أو يتجاوز `MAX_JSON_DEPTH` أو ليس JSON object | تصنيف `INVALID` مع `ERR_CLEANING_PAYLOAD_SIZE_EXCEEDED` / `ERR_CLEANING_PAYLOAD_DEPTH_EXCEEDED` / `ERR_CLEANING_PAYLOAD_INVALID_JSON` |
| **UT-04** | `test_payload_classifier_service.py` | غياب `description` أو `provider_institution_name` أو طولهما `<= 2` بعد trimming | تصنيف `INVALID` مع `ERR_CLEANING_CORE_CONTENT_INVALID` |
| **UT-05** | `test_payload_classifier_service.py` | غياب `source_url` مع وجود رابط بوابة المصدر | تصنيف `INVALID` مع `ERR_CLEANING_MISSING_SOURCE_URL` (رابط البوابة لا يحل محل `source_url`) |
| **UT-06** | `test_payload_classifier_service.py` | `title` فارغ أو بطول حرفين بعد trimming مع صلاحية المحتوى والجهة | تصنيف `INCOMPLETE` مع إدراج `"title"` في `missing_fields` وعدم توليد عنوان تلقائي |
| **UT-07** | `test_payload_classifier_service.py` | وجود `application_url_candidate` فقط دون `final_application_url` معتمد (`link_verification_status != "valid"`) | تصنيف `INCOMPLETE` مع إدراج `"application_url"` في `missing_fields` |
| **UT-08** | `test_payload_classifier_service.py` | وجود حقل مجهول غير معرّف في العقد `1.0` | تصنيف `INVALID` مع `ERR_CLEANING_UNKNOWN_FIELDS` والإبقاء على `raw_payload` الأصلي سليماً |
| **UT-09** | `test_content_normalizer_service.py` | وصف يحتوي HTML/CSS متداخلاً و`<script>` وentities (`&amp;`) ومحارف تحكم ونص عربي/إنجليزي مختلط مع RTL | إرجاع plain text نظيف خالٍ من الوسوم مع الحفاظ على النص العربي والإنجليزي وعلامات الترقيم ذات المعنى |
| **UT-10** | `test_content_normalizer_service.py` | تاريخ بصيغة ISO مع منطقة زمنية مقابل تاريخ ملتبس (`03/04/2027`) أو تاريخ هجري أو دون منطقة زمنية | تحويل الأول إلى UTC ISO 8601؛ إبقاء الملتبس/الهجري `None` في الحقل المعياري مع تسجيل `unchanged_ambiguous` |
| **UT-11** | `test_content_normalizer_service.py` | تمويل واضح (`25000 USD`) مقابل عبارة `"fully funded"` أو عملة مبهمة | استخراج `Decimal("25000.00")` و`"USD"` للأول؛ إبقاء المبلغ والعملة `None` للثاني مع الحفاظ على `funding_description` |
| **UT-12** | `test_reference_matcher_service.py` | مطابقة دقيقة/alias لجهة ودولة ومدينة وتخصص، مقابل مرشحين متقاربين أو قيمة `"worldwide"` | إسناد FK فقط للمطابقة الفريدة فوق العتبة؛ تسجيل `ambiguous`/`unmatched` دون FK للباقي، وعدم إنشاء أي صف مرجعي جديد |
| **UT-13** | `test_quality_gate_service.py` | سجل صُنف `COMPLETE` في المرحلة 2 لكن `title` تحول لنص فارغ بعد إزالة HTML في المرحلة 3 | خفض التصنيف إلى `INCOMPLETE` مع `ERR_CLEANING_CRITICAL_FIELD_DEGRADED` |
| **UT-14** | `test_quality_gate_service.py` | قيمة اختيارية مخالفة للقيد (مثل `funding_amount` سالب) | استبعاد القيمة الاختيارية (`None`) وتسجيل `invalid_excluded` دون خفض `COMPLETE` |
| **UT-15** | `test_circuit_breaker_service.py` | فشل `readiness_fn` ينقل الحالة من `CLOSED` إلى `OPEN`، ثم نجاح الفحص في `HALF_OPEN` يعيدها `CLOSED` | منع أي حجز أثناء `OPEN` مع رفع `CleaningCircuitOpenError` |
| **UT-16** | `test_cleaning_orchestrator_service.py` | حدوث `CleaningDbDisconnectError` أثناء معالجة مهام نشطة في الذاكرة | تفعيل `cancel_event`، إلغاء المهام الجارية دون ابتلاع `asyncio.CancelledError`، فتح `CircuitBreaker`، وعدم زيادة `retry_count` |
| **UT-17** | `test_reconciliation_scheduler_service.py` | تشغيل `run_reconciliation_cycle()` بينما `CircuitBreaker` في حالة `OPEN` | إرجاع `SKIPPED_DB_UNAVAILABLE` وعدم استدعاء `find_unprocessed_or_stalled_operations` |
| **UT-18** | `test_reconciliation_scheduler_service.py` | فشل `try_acquire_reconciliation_sweep_lock()` (نسخة تطبيق أخرى تنفذ المسح) | إرجاع `SKIPPED_SWEEP_LOCKED` وعدم تشغيل أي دفعة |
| **UT-19** | `test_reconciliation_scheduler_service.py` | `orchestrator.trigger_operation_cleaning` يُرجع `None` لدفعة (قفل العملية محجوز) وينجح لأخرى | تسجيل الأولى ضمن `skipped_active_operation_ids` والثانية ضمن `dispatched_operation_ids` وتحرير قفل المسح في `finally` |

---

## 2. اختبارات التكامل (`tests/integration/modules/cleaning/`)

| المعرّف | الملف المستهدف | السيناريو | النتيجة المتوقعة |
| :--- | :--- | :--- | :--- |
| **IT-01** | `test_atomic_claim_and_fencing.py` | تشغيل عاملين متزامنين يستدعيان `claim_next_records` على الدفعة نفسها (`SELECT ... FOR UPDATE SKIP LOCKED`) | لا يحصل العاملان أبداً على نفس `raw_grant_detail_id`؛ لكل سجل `claim_token` و`fencing_version` فريد |
| **IT-02** | `test_atomic_claim_and_fencing.py` | انتهاء `lease_expires_at` واستعادة عامل ثانٍ للسجل، ثم محاولة العامل الأول تنفيذ `renew_lease` أو `finalize_opportunity_atomic` | رفض تجديد وكتابة العامل الأول (`CleaningClaimLostError`) ونجاح حفظ العامل الثاني فقط |
| **IT-03** | `test_atomic_claim_and_fencing.py` | سجل بحالة `FAILED` (`failed_permanently`) أو `retry_count >= max_retries` | عدم التقاطه تلقائياً بواسطة `claim_next_records` |
| **IT-04** | `test_atomic_claim_and_fencing.py` | تغيير قيمة `cleaning_worker_concurrency` في `system_settings` أثناء تشغيل عملية قائمة | استمرار العملية القائمة بالقيمة المقروءة عند بدئها، واعتماد القيمة الجديدة بعد إعادة تشغيل التطبيق |
| **IT-05** | `test_finalization_idempotency_and_rollback.py` | حقن خطأ FK عند إدراج `opportunity_countries` أثناء `finalize_opportunity_atomic` | تراجع كامل (`ROLLBACK`): لا صف في `opportunities` ولا في `cleaning_results`، وبقاء بقية سجلات الدفعة غير متأثرة |
| **IT-06** | `test_finalization_idempotency_and_rollback.py` | سجل `INVALID` من المرحلة 2 يُنهى عبر `finalize_failure_atomic` | إنشاء صف `cleaning_results` بحالة `FAILURE` و`completed_opportunity_id = NULL`، وعدم إنشاء أي صف في `opportunities` |
| **IT-07** | `test_finalization_idempotency_and_rollback.py` | محاكاة فقدان تأكيد `COMMIT` وإعادة الاستدعاء | اكتشاف `cleaning_results` الموجود عبر `UNIQUE(raw_grant_detail_id)` دون إنشاء فرصة أو نتيجة مكررة |
| **IT-08** | `test_finalization_idempotency_and_rollback.py` | محاولة إعادة حفظ فرصة تحمل `is_human_reviewed = TRUE` | رفض الاستبدال الصامت ورفع `CleaningReviewedRecordError` |
| **IT-09** | `test_operation_completion_and_reconciliation.py` | دفعة من 3 سجلات (`COMPLETE`، `INCOMPLETE`، `FAILURE`) | عدم إصدار `OperationCleaningCompletedEvent` قبل تثبيت السجل الثالث؛ ثم إصداره بالأعداد الدقيقة `(1, 1, 1)` |
| **IT-10** | `test_operation_completion_and_reconciliation.py` | عملية `ScrapeOperation` بحالة `completed` أو `partial` تجاوزت `grace_period` وفُقدت إشارة بدء التنظيف لها بسبب انقطاع DB | `run_reconciliation_cycle()` يكتشف العملية ويعيد تشغيل التنظيف حتى الاكتمال |
| **IT-11** | `test_operation_completion_and_reconciliation.py` | دفعة `COMPLETED` جارية حالياً ولأحد سجلاتها `processing_status = 'PROCESSING'` و`lease_expires_at > NOW()` | استعلام `find_unprocessed_or_stalled_operations` **يستثني الدفعة بالكامل** ولا يعيد تشغيل التنظيف عليها |
| **IT-12** | `test_operation_completion_and_reconciliation.py` | دفعة `completed` أو `partial` أنهت الكشط للتو (داخل `grace_period` البالغة 120 ثانية) ولم يبدأ أول claim بعد | استعلام `find_unprocessed_or_stalled_operations` يستثنيها لمنع سباق التزامن مع `ScraperService` |
| **IT-13** | `test_operation_completion_and_reconciliation.py` | دفعة `COMPLETED` توقف فيها worker وانتهت جميع leases الخاصة بها (`lease_expires_at < NOW()`) مع بقاء سجلات بلا `cleaning_results` | استعلام `find_unprocessed_or_stalled_operations` يلتقطها بنجاح وتُستعاد المعالجة دون تكرار السجلات المكتملة سابقاً |
| **IT-14** | `test_operation_completion_and_reconciliation.py` | سباق تزامن مصطنع بين `SCRAPE_COMPLETION_HOOK` و`RECONCILIATION_SCAN` على نفس `operation_id` عبر جلستي PostgreSQL | قفل `pg_try_advisory_lock(operation_id)` يسمح بمرور استدعاء واحد فقط وتخطي الآخر بأمان دون أي خطأ |

---

## 3. اختبارات اللياقة المعمارية (Architecture Fitness — للمراجعة مع المستخدم)

- التحقق عبر `ArchUnitPython` و`Enola` و`KG-ARCHMAP` من:
  - عدم وجود أي اعتماد من `src.modules.cleaning` على `src.api` أو `src.modules.scraping` أو `httpx` أو `playwright` أو `crawl4ai`.
  - خلو `src/` بالكامل من الاعتماديات الدائرية (`0 cycles`) ودرجة صحة `KG-ARCHMAP >= 90/100`.
  - التزام جذر `src/modules/cleaning/` بملفات `__init__.py` و`models.py` و`exceptions.py` فقط (`ARCH-009`).
