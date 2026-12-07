---
id: 01M8KEX4MG3Q3HX7NYJX83TSYG
---
# خطة التنفيذ: خدمة تنظيف البيانات (Feature 3 — Data Cleaning Pipeline)

- **المشروع:** `Afaq-AI-Service` (Modular Monolith — Clean Architecture — Python 3.12 / FastAPI / Pydantic v2 / PostgreSQL / Prisma)
- **التاريخ:** 2026-11-29
- **المرجع التصميمي:** `Feature-3-Data-Cleaning-LLD.md` (المحدّث بمهمة المطابقة الدورية كل 30 دقيقة)، `Feature 3 HLD`، `ADR 0001`، `ADR 0002`، `ADR 0003`، `IMPL-001`, `IMPL-002`
- **المرجع البرمجي الفعلي:** `src-code.zip` (`Afaq-AI-Service`) + `schema.prisma` (`Afaq-Backend` الأساسي)

---

## 1. تدقيق القيود المعمارية والأهداف المستبعدة (Constraints & Non-Goals)

### 1.1 القواعد المعمارية الملزمة
- **فصل الطبقات وهيكل الوحدة (`ARCH-004`, `ARCH-006`, `ARCH-009`):**
  - جذر الوحدة `src/modules/cleaning/` مخصص حصراً لثلاثة ملفات فقط: `__init__.py` و`models.py` و`exceptions.py`.
  - جميع خدمات المجال تقع داخل `src/modules/cleaning/services/` بلاحقة إلزامية `*_service.py`.
  - يُمنع استيراد `src/api/**` أو `src/modules/scraping/**` أو عملاء الشبكة/المتصفح (`httpx`, `playwright`, `crawl4ai`) داخل `src/modules/cleaning/`.
  - تُحصر جميع استعلامات Prisma والـ Raw SQL الذرية داخل `src/modules/core/database/repositories/cleaning_repository.py`.
- **ملكية قاعدة البيانات المركزية (`ADR 0003`):**
  - مستودع قاعدة البيانات المركزي هو المالك الوحيد للـ canonical `schema.prisma` ومجرى `migrations/`.
  - لأغراض **الاختبار المحلي المعزول على جهازك فقط**، يُجهّز سكربت SQL تهيئة لقاعدة الاختبار المحلية (`*_test`) يضيف جداول Feature 3 والجداول المرجعية المطابقة حرفياً لمخطط `Afaq-Backend` (`countries`, `cities`, `institutions`, `major_categories`, `majors`, `education_levels`, `special_statuses`, `languages_master`, `system_settings`, `change_log`) دون أي تعديل على قاعدة الإنتاج ودون إنشاء `migrations/` دائمة في `Afaq-AI-Service`.
- **حماية ملفات قواعد العمارة (`AGENT.md §1`):**
  - يُمنع تعديل `tests/architecture/test_architecture.py` أو `enola-intent.yaml` أو `.archmap.toml` أو `sonar-project.properties` دون أمر صريح ومباشر من المستخدم.
- **ضوابط الاختبارات (`ARCH-008`, `AGENT.md §4`):**
  - يُمنع منعاً باتاً وضع أي assertions على زمن التنفيذ أو latency داخل اختبارات `pytest`.
  - يُمنع كتابة اختبارات boilerplate للتحقق من سلوك Pydantic الأساسي.
- **بوابات الجودة (`AGENT.md §5–6`):**
  - `ruff check .` (0 أخطاء)، `black --check .` (0 ملفات)، `ArchUnitPython` (100% pass)، `KG-ARCHMAP` (0 cycles، 0 layer violations، Score $\ge 90$)، `Enola` (exit 0)، `SonarQube` (0 BLOCKER/HIGH/MEDIUM، تعقيد معرفي $\le 15$)، `Gitleaks` (0 leaks)، `Trivy` (0 CRITICAL)، و`Pact` (عدم كسر أي عقد قائم).

### 1.2 خارج النطاق (Explicit Non-Goals)
- لا توجد أي REST API endpoints عامة جديدة لتشغيل التنظيف يدوياً في Feature 3.
- لا تعديل على `raw_grant_details.raw_payload` ولا استبدال صامت للفرص التي خضعت لمراجعة بشرية (`is_human_reviewed = true`).
- لا إنشاء صفوف جديدة في جداول `core` المرجعية، ولا إنشاء جدول `CleaningRun`، ولا إنشاء جدول عملات، ولا حفظ نتائج وسيطة في قاعدة البيانات.
- لا تنفيذ لأي استدعاءات شبكة أو DNS أو Playwright داخل وحدة التنظيف.
- لا تطبيق لميزات النشر (`PUBLISHED`) أو خوارزميات المطابقة مع المستخدمين (`Matching`).

---

## 2. المواءمات الحرجة المكتشفة من الكود الفعلي ومخطط الباك إند

| البند | الواقع الفعلي في الكود / المخطط | الأثر المباشر على التنفيذ |
| :--- | :--- | :--- |
| **`RawOpportunityPayload`** | يقع في `src/modules/scraping/extraction_contract.py` (وليس `models.py`)؛ حقوله الفعلية: `funding_description`, `is_remote`, `eligible_countries`, `study_locations`, `education_levels`, `majors`, `special_statuses`. | إضافة الحقل المطلوب `schema_version: Literal["1.0"]` دون قيمة افتراضية، مع استثناء `"schema_version"` من `LEVEL2_ALLOWED_FIELDS` حتى لا يتأثر تحقق قوالب الكشط. يطابق ذلك العقد المرجعي الذي يشترط أن يصدر المنتج الإصدار صراحةً. |
| **حقول وصفية خارج `raw_payload`** | `final_application_url`, `link_verification_status`, `title_language`, `body_language`, `opportunity_group_id` أعمدة مباشرة في `raw_grant_details`. | تمريرها ضمن `RawRecordMetadata` إلى المرحلة 2 وعدم توقع وجودها داخل JSON. |
| **حالة اكتمال `ScrapeOperation`** | تُخزّن بأحرف صغيرة `"completed"` (`OperationStatus.COMPLETED.value`) في `coordinator.py`؛ وعمود `completed_at` موجود مسبقاً. | استخدام `status IN ('completed', 'partial')` في استعلام وفهرس مهمة الـ 30 دقيقة (`idx_so_completed_reconciliation`). |
| **جداول المراجع في `Afaq-Backend`** | جميعها تستخدم `UUID` و`is_active`: `countries` (`iso_code`, `iso_code2`, `nationality_name_*`)، `cities` (`country_id`)، `institutions` (`short_name_*`, `country_id`, `city_id`)، `majors` (`category_id`)، `education_levels` (`code`)، `special_statuses`، `languages_master` (`iso_code`). | بناء استراتيجيات `ReferenceMatcherService` مباشرة على هذه الأعمدة الفعلية مع صفر تعارضات عند دمج المخططين. |
| **سجل الإعدادات والتدقيق** | جدولا `system_settings` (`key`, `value`) و`change_log` موجودان بالفعل في مخطط `Afaq-Backend`. | قراءة `cleaning_worker_concurrency` من `system_settings` عند بدء تشغيل التطبيق واستخدام `change_log` لتدقيق المراجعة البشرية دون إنشاء جداول مكررة. |

---

## إغلاق المرحلة 0 — IMPL-002

أُغلقت القرارات الستة في `سجل قرارات التنفيذ.md` بتاريخ 2026-11-29: يشمل التنظيف الحالات `completed` و`partial`؛ مفتاح التوازي `cleaning_worker_concurrency` من `system_settings` بقيمة افتراضية `4` ونطاق `1–32`؛ حدود `raw_payload` هي `5,242,880` بايت و`MAX_JSON_DEPTH = 10` و`200,000` حرف لكل حقل نصي؛ الاسم النهائي للجدول `opportunities` مع استخدام `change_log` وتدقيق `is_human_reviewed`, `reviewed_by`, `reviewed_at`; إعدادات reconciliation هي `grace_period_seconds = 120` و`max_operations_per_sweep = 20` مع الحماية الثلاثية؛ ويُقبل `final_application_url` فقط عندما تكون `link_verification_status == "valid"` وإلا يصنف السجل `INCOMPLETE`.

اكتمل `T-0.2` وفقاً لـ `IMPL-003`؛ يمكن المضي قدماً في Batch 1.

## 3. خريطة المراحل المرتبة بالتبعيات (Dependency-Ordered Phases)

| المرحلة | الهدف الرئيسي | المخرجات الأساسية | بوابة الانتقال للمرحلة التالية |
| :--- | :--- | :--- | :--- |
| **Phase 0** | التحقق المرجعي وحسم النقاط المفتوحة | اعتماد IMPL-002: الحالات `completed` و`partial`، إعدادات `system_settings`, حدود payload، جدول `opportunities`, تدقيق `change_log`, إعدادات reconciliation وأسبقية `application_url` | توثيق القرارات في `سجل قرارات التنفيذ.md` |
| **Phase 1** | العقود، طلب تغيير القاعدة المركزية، وتجهيز قاعدة الاختبار المحلية | تحديث `extraction_contract.py` و`details_phase.py`، مراجعة PR القاعدة المركزية، وسكربت تهيئة + بذر بيانات وهمية لقاعدة الاختبار المحلية (`*_test`) | نجاح بذر البيانات الوهمية محلياً وتمرير اختبارات `scraping` الحالية |
| **Phase 2** | النماذج الأساسية والاستثناءات والبروتوكولات | `src/modules/cleaning/{__init__.py,models.py,exceptions.py}` + إعدادات `settings.py` | خلو النماذج من أي اعتماد على `api` أو `scraping` أو DB |
| **Phase 3** | خدمات المجال المحضة في الذاكرة واختبارات الوحدة | `PayloadClassifierService`, `ContentNormalizerService`, `ReferenceMatcherService`, `QualityGateService`, `CircuitBreakerService` + `UT-01..UT-16` | نجاح جميع اختبارات الوحدة في الذاكرة بنسبة 100% دون DB أو شبكة |
| **Phase 4** | طبقة البيانات والتزامن واختبارات التكامل المحلية | `CleaningRepository` (الحجز الذري `SKIP LOCKED`، `heartbeat`، `advisory locks`، استعلام الـ 30 دقيقة، التثبيت الذري) + `IT-01..IT-08` | نجاح اختبارات التزامن والـ Fencing والـ Rollback على قاعدة الاختبار المحلية |
| **Phase 5** | التنسيق، مهمة الـ 30 دقيقة، والربط التطبيقي | `CleaningOrchestratorService`, `ReconciliationSchedulerService`, ربط `coordinator.py` و`src/main.py` + `UT-17..UT-19` و`IT-09..IT-14` | نجاح اختبارات منع تداخل الدفعات النشطة واستعادة الدفعات الفائتة محلياً |
| **Phase 6** | التحقق المحلي المعزول وبوابات الجودة على جهازك | تشغيل الحزمة الكاملة لوحدة التنظيف محلياً + `ruff`, `black`, `ArchUnit`, `KG-ARCHMAP`, `Enola`, `Gitleaks`, `Trivy`, `SonarQube` | 0 مخالفات معمارية، درجة `KG-ARCHMAP >= 90`، 0 issues عالية/متوسطة |
| **Phase 7** | الاختبار النهائي المتكامل على Codespaces عبر SSH والإطلاق الآمن | تشغيل `scripts/codespaces_test_setup.sh` و`scripts/codespaces_test.sh` عبر SSH (الكشط + التنظيف + الـ 30 دقيقة + Pact + Smoke) وخطة Cutover/Rollback | تقرير تحقق نهائي ناجح وجاهزية فتح PR للدمج |

---

## 4. استراتيجية الاختبار على مرحلتين (Local Isolated vs. Codespaces E2E)

### 4.1 الاختبار المحلي على جهازك (عزل كامل لوحدة التنظيف)
- **لا يُشغّل المشروع كاملاً ولا Chromium محلياً.**
- **المستوى الأول (Unit — في الذاكرة):** تشغيل `uv run pytest tests/unit/modules/cleaning/` للتحقق الحتمي من التصنيف، التطبيع، المطابقة، بوابة الجودة، قاطع الدائرة، ومنطق الجدولة.
- **المستوى الثاني (Integration — قاعدة الاختبار المحلية بالبيانات الوهمية):**
  - استهداف قاعدة البيانات المحلية الموجودة على جهازك عبر `DATABASE_URL` و`DIRECT_URL` مع فرض حارس الأمان الصارم (مضيف `localhost`/`127.0.0.1`/`::1` واسم قاعدة ينتهي بـ `_test` تماماً كما في `scripts/seed_test_db.py`).
  - تشغيل سكربت تهيئة وبذر بيانات وهمية (`scripts/seed_cleaning_test_db.py`) يُنشئ:
    - صفوفاً مرجعية واقعية (دول، مدن، مؤسسات بأسماء عربية/إنجليزية ومختصرة، تخصصات، مستويات تعليمية، لغات، و`system_settings`).
    - عمليات كشط وهمية تغطي جميع السيناريوهات: دفعتا `completed` و`partial` طبيعيتان بفرص (`COMPLETE`, `INCOMPLETE`, `INVALID`)، دفعة `completed` أو `partial` تجاوزت `grace_period` بلا نتائج (لمحاكاة انقطاع DB عند انتهاء الكشط)، دفعة `completed` أو `partial` جارية حالياً تملك `lease` نشطة (للتأكد أن مهمة الـ 30 دقيقة لا تلمسها)، ودفعة بـ `lease` منتهية الصلاحية (لاختبار الاستعادة).
  - تشغيل `uv run pytest tests/integration/modules/cleaning/` والتحقق من النتائج الفعلية في جداول `opportunities` و`cleaning_results` و`opportunity_cleaning_states`.

### 4.2 الاختبار النهائي المتكامل على GitHub Codespaces عبر SSH
- بعد استقرار الاختبار المحلي ودفع الفرع (`feat/feature-3-data-cleaning`)، يُفتح اتصال SSH مع Codespaces لتشغيل المشروع كاملاً:
  1. تهيئة البيئة وتطبيق المخطط عبر `bash scripts/codespaces_test_setup.sh`.
  2. تشغيل الاختبارات المتدرجة عبر `bash scripts/codespaces_test.sh` (الأوضاع: `unit`, `contracts`, `postgres`, `browser`, `boundary`, `smoke`, و`all`) للتحقق من التدفق الكامل: كشط فعلي → حفظ `RawGrantDetail` مع `schema_version="1.0"` → تشغيل التنظيف تلقائياً بعد `COMMIT` → التحقق من `cleaning_results` و`opportunities` → التحقق من `ReconciliationSchedulerService` → عدم كسر عقود `Pact`.
  3. تنظيف بيانات الاختبار وإيقاف العمليات الخلفية وتوثيق تقرير النتائج مع رقم الـ commit SHA.

---

## 5. خطة الإطلاق الآمن والتراجع (Safe Rollout & Non-Destructive Rollback)

1. **ترتيب النشر الإلزامي (Expand-and-Contract):**
   - **(1) قاعدة البيانات المركزية:** دمج PR المخطط في مستودع قاعدة البيانات المركزي وتطبيق migrations التزايدية عبر CI ثم نشر حزمة Prisma Client الجديدة.
   - **(2) منتج الكشط أولاً:** نشر تحديث `extraction_contract.py` و`details_phase.py` لإصدار `schema_version: "1.0"` بينما يظل `CLEANING_ENABLED=false` و`CLEANING_RECONCILIATION_ENABLED=false` حتى تنتهي العمليات الجارية بالعقد القديم.
   - **(3) تفعيل التنظيف ومهمة الـ 30 دقيقة:** تفعيل التنظيف تدريجياً مع مراقبة السجلات المنظمة (`operation_id`, `raw_grant_detail_id`, `outcome`, `failure_code`, `trigger_source`, `fencing_version` — دون تسجيل `raw_payload` أو `claim_token`).
2. **التراجع الآمن (Non-Destructive Rollback):**
   - إيقاف `CLEANING_RECONCILIATION_ENABLED=false` و`CLEANING_ENABLED=false` فوراً لمنع أي حجوزات جديدة مع الاحتفاظ بجميع الفرص والنتائج والبيانات الخام وتعديلات المراجعة البشرية.
   - يُمنع تنفيذ أي `DROP TABLE` أو down-migration مدمر بعد الإطلاق.
