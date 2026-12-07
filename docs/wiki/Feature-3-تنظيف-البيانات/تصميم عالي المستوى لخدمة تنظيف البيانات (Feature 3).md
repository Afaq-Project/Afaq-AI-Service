---
id: 01M8E0QCQWR4RPZH887W56Q1Z4
order: 5000
---
# تصميم عالي المستوى: خدمة تنظيف البيانات (Feature 3)

- **الحالة:** مسودة HLD/RFC؛ التصميم التشغيلي محسوم وفق القرارات أدناه، بينما يظل اعتماد تغييرات schema مسؤولية مستودع قاعدة البيانات المركزي.
- **النطاق:** إضافة مسار cleaning بعد اكتمال عملية scraping وحفظ outcome لكل سجل ومتابعة اكتمال العملية.
- **مراجع:** متطلبات الخدمة حسب المراحل، مسودة مخطط قاعدة البيانات، وADR 0002 لحجز السجلات والـ workers.

## 1. نظرة عامة والنطاق

### الهدف

إضافة pipeline حتمي لتحويل جميع سجلات scraping التابعة إلى ScrapeOperation مكتملة إلى فرص معيارية قليلة من scraping artifacts، وربط الكيانات التي تطابق صفوف core، وتصنيف كل سجل بنتيجة نهائية. تحفظ كل فرصة ونتيجتها في transaction ذرية مستقلة؛ وتكتمل عملية التنظيف عندما تكون لكل RawGrantDetail نتيجة نهائية.

### ضمن النطاق

- تشغيل التنظيف تلقائياً بعد اكتمال ScrapeOperation.
- التحقق من عقد JSON وتصنيف المدخل وفق قواعد Phase 2 الثابتة.
- تطبيع النصوص إلى plain text، وإزالة HTML/CSS وبقايا scraping، وتطبيع التواريخ والتمويل عند وضوحهما.
- مطابقة القيم المرجعية مع الصفوف الموجودة فقط.
- حفظ complete وincomplete في Completed Opportunities وتسجيل النتيجة النهائية في Results.
- إدارة claim والـ lease واستعادة السجلات المتروكة ومراقبة اكتمال العملية.

### خارج النطاق

- تعديل RawGrantDetail.raw_payload أو تنظيف invalid بعد Phase 2؛ يسجل كـ failure ويتجاوز المراحل اللاحقة.
- النشر أو matching للمستخدم النهائي.
- إجراء network/DNS/browser calls أو تنزيل المرفقات أثناء التنظيف.
- حفظ HTML أو تنسيقات العرض أو إنشاء جدول عملات.
- حفظ النتائج الوسيطة أو إنشاء جدول CleaningRun.

### الافتراضات والقيود

- المشروع Modular Monolith يتبع Clean Architecture. قاعدة البيانات الحالية PostgreSQL عبر Prisma، وفيها ScrapeOperation وRawGrantDetail وCleanedOpportunity.
- لا توجد حالياً src/modules/cleaning/ ولا جدول Results في schema.prisma؛ كلاهما تغيير جديد مقترح.
- كل RawGrantDetail ذات operation_id واحدة تشكل دفعة التنظيف المنطقية كاملة. لا يوجد حد batch-size؛ worker concurrency فقط يحدد عدد السجلات التي تعمل بالتوازي.
- التحويل والمطابقة لكل opportunity في الذاكرة حتى اكتمال مراحلها؛ الحفظ ذرّي لكل سجل، وليس transaction واحدة للعملية كلها.
- قواعد التنظيف والتصنيف ثابتة. يحمل RawOpportunityPayload حقلاً صريحاً schema_version بقيمة 1.0؛ يجب تحديث منتج scraping لإصداره في JSON وعدم استنتاج الإصدار من شكل الحقول.
- يستخدم claim token عشوائياً جديداً لكل claim. يجب اشتراط تطابقه وصلاحية lease في heartbeat وfinalization، بما يمنع worker قديم من الكتابة بعد إعادة الحجز. تظل lease خمس دقائق مع تجديد موصى به كل دقيقة وفق ADR 0002. يجب نجاح database readiness check قبل بدء operation وقبل كل claim؛ يوقف circuit breaker الحجوزات مؤقتاً إذا فشل الفحص. إذا انقطع الاتصال أثناء المعالجة، تلغي workers مهامها في الذاكرة فوراً ولا تزيد retry_count؛ تستعاد السجلات بعد نجاح readiness وانتهاء lease أو reconciliation.
- اعتماد Results وتمثيل incomplete يملكه مستودع قاعدة البيانات المركزي وفق ADR 0003؛ المسودة ليست schema معتمداً.
- لا توجد أحجام أو أهداف throughput معتمدة بعد. يضبط worker concurrency ضمن قدرة deployment؛ تظل حدود النص وعمق JSON ضمن سقف payload الحالي 5 MB وتحدد أثناء التنفيذ وفق الذاكرة المتاحة.
- بعد نجاح تحديث ScrapeOperation إلى completed، يستدعي scraping orchestrator التنظيف داخلياً مع operation_id. تستعيد reconciliation scan العمليات المكتملة التي لم تحصل جميع سجلاتها على Results. لا يضاف broker أو CleaningRun table.

## 2. الأثر المعماري والتكامل (C4 Delta)

### ملخص التغييرات

| التصنيف | المكون | الأثر |
| --- | --- | --- |
| Modified | Scraping orchestration | استدعاء cleaning داخلياً بعد commit حالة اكتمال ScrapeOperation؛ يسمح التكرار الآمن ويدعمه reconciliation scan. |
| New | Cleaning module (src/modules/cleaning/) | التحقق والتطبيع والمطابقة والتصنيف وتنسيق مراحل السجل دون اعتماد على transport. |
| New | Cleaning repository | قراءة raw/reference data، claim/heartbeat/reclaim، وحفظ finalization في transaction. |
| Modified | Central database schema | اعتماد claim state وResults وتمثيل incomplete والعلاقات المرجعية. |
| Affected (Read-Only) | ScrapeOperation وRawGrantDetail | مصدر immutable للمدخلات؛ operation_id يحدد الدفعة. |
| Affected (Read-Only) | جداول core المرجعية | lookup للمدن والدول والمؤسسات والتخصصات وغيرها؛ لا تنشأ صفوف جديدة. |
| Affected (Read-Only) | Publication/Matching consumers | استهلاك الفرص بعد commit؛ incomplete ليست منشورة أو جاهزة للنشر. |
| Affected (Read-Only) | Scrape API | لا يتغير العقد العام ضمن التصميم الحالي. |

### مخطط التكامل

```mermaid
flowchart LR
  subgraph Internal["حد الثقة: scraping الداخلي"]
    Scrape["[Modified] Scraping orchestration"]
    Op["[Existing] ScrapeOperation"]
    Raw["[Existing] RawGrantDetail"]
  end
  subgraph AppDB["حد الثقة: التطبيق وقاعدة البيانات"]
    Trigger["[New] Internal completion trigger"]
    Clean["[New] Cleaning module"]
    Repo["[New] Cleaning repository"]
    State["[New] Claim state and leases"]
    Results["[New] Results"]
    Opp["[Modified] Completed Opportunities"]
    Refs["[Existing] Core reference tables (read-only)"]
  end
  Consumer["[Affected] Publication and matching consumers"]
  Scrape -->|"writes raw records to"| Raw
  Scrape -->|"updates operation status"| Op
  Scrape -->|"invokes after operation commit"| Trigger
  Trigger -->|"reads completed operation_id from"| Op
  Trigger -->|"starts operation batch"| Clean
  Clean -->|"delegates persistence and lookups to"| Repo
  Repo -->|"reads raw payload (read-only)"| Raw
  Repo -->|"reads reference rows (read-only)"| Refs
  Repo -->|"reads and updates claims/leases"| State
  Repo -->|"writes final outcomes"| Results
  Repo -->|"writes complete/incomplete opportunities"| Opp
  Trigger -->|"queries terminal outcomes from"| Results
  Consumer -->|"reads committed opportunities from"| Opp
```

## 3. تدفق التنفيذ من البداية للنهاية

```mermaid
sequenceDiagram
  participant Scraper as Scraping_Orchestration_Modified
  participant CleanerTrigger as Cleaning_Trigger_New
  participant Worker as Cleaning_Worker_New
  participant Repo as Cleaning_Repository_New
  participant DB as PostgreSQL_Schema_Modified
  participant Downstream as Downstream_Consumers_Affected

  Scraper->>DB: Mark ScrapeOperation complete
  Scraper->>CleanerTrigger: Invoke cleaning internally with operation_id
  CleanerTrigger->>Repo: Check database readiness before starting/claiming
  alt Database unavailable
    Repo-->>CleanerTrigger: Open circuit, do not reserve records
  else Database ready
    CleanerTrigger->>Repo: Claim eligible RawGrantDetail records
  Repo->>DB: Atomic claim with lease and fencing token
  DB-->>Repo: Claimed records for operation_id
  loop Each raw record within worker concurrency
    Worker->>Repo: Read immutable raw payload
    Repo->>DB: Load payload and reference rows
    DB-->>Repo: Structured input and reference candidates
    alt Phase 2 invalid or unsupported input
      Worker->>Repo: Finalize failure
      Repo->>DB: Transaction: verify claim, write Results failure, release claim
    else complete or incomplete eligible input
      Worker->>Worker: Normalize, match and validate in memory
      Worker->>Repo: Finalize opportunity and result
      Repo->>DB: Transaction: verify fencing, save opportunity and relations, save Results, release claim
      DB-->>Repo: Commit
    end
    opt Database connection is lost during active processing
      Worker->>Worker: Cancel in-memory work, do not increment retry_count
      Worker-->>Repo: Stop processing, lease may expire
    end
  end
  end
  opt Worker crashes or lease expires after readiness is restored
    Repo->>DB: Atomically reclaim expired lease
    DB-->>Repo: New claim token
    Worker->>Repo: Stale worker tries to finalize
    Repo-->>Worker: Reject stale claim, discard uncommitted output
  end
  CleanerTrigger->>Repo: Check terminal results for operation_id
  Repo->>DB: Query all raw records and Results for operation
  DB-->>Repo: Per-record outcomes
  CleanerTrigger-->>Downstream: Deliver committed outcomes and operation-complete signal
```

كل سجل complete أو incomplete ينهي مراحله ويحفظ مستقلاً. failure كتابة سجل واحد يتراجع كاملاً ولا يلغي بقية العملية. invalid يسجل failure دون opportunity. اكتمال operation يتطلب outcome نهائياً لكل RawGrantDetail تابع لها.

## 4. عقود API والأحداث

لا يقترح هذا التصميم endpoint عام جديداً. بدء التنظيف يتم بإشارة داخلية عند اكتمال scraping. هذه عقود منطقية، ولا تثبت وجود broker/outbox قائم.

| العقد | الغرض والحقول | الإقرار | التوافق وidempotency |
| --- | --- | --- | --- |
| Internal cleaning invocation | operation_id؛ تقرأ السجلات من قاعدة البيانات بعد اكتمال ScrapeOperation. | استدعاء داخلي بعد commit؛ لا يحتاج public response. | يسمح بإعادة الاستدعاء؛ claim الذري وunique raw result/opportunity يمنعان الكتابة المكررة. reconciliation scan يعيد المحاولة عند غياب النتائج النهائية. |
| Internal operation-complete notification | operation_id وأعداد complete/incomplete/failure ووقت الاكتمال. | application-level signal بعد اكتمال جميع النتائج؛ لا يغير public API. | يصدر بعد وجود outcome نهائي لكل raw record؛ يمكن إعادة التسليم، وعلى المستهلك إزالة التكرار باستخدام operation_id. |
| Public API | لا endpoint cleaning جديد في النطاق. | لا تغيير في REST contract القائم. | endpoint تشغيل يدوي يحتاج قراراً وصلاحيات مستقلة إذا طلب لاحقاً. |

يتطلب الإصدار الحالي تحديث RawOpportunityPayload (المعلن حالياً عبر constant فقط) ليحتوي schema_version: Literal["1.0"] وإصداره داخل JSON من producer. يحدث المنتج والـ validator معاً؛ لا يفعّل cleaning حتى تنتهي العمليات القديمة التي بدأت قبل نشر هذا العقد. لا يستنتج worker الإصدار من شكل JSON؛ الإصدار المفقود أو غير المدعوم يعالج وفق Phase 2 ويظل raw payload محفوظاً.

## 5. نموذج البيانات وخطة migration

### التغييرات المقترحة

- ScrapeOperation وRawGrantDetail يبقيان المصدر؛ operation_id تجمع سجلات الدفعة.
- OpportunityCleaningState (مقترح): حالة المعالجة والتصنيف، diagnostics، retry counters، lease expiry، heartbeat وclaim/fencing ownership.
- Results (مقترح): outcome نهائي لكل RawGrantDetail، failure/diagnostics، input contract version، ومرجع opportunity nullable. unique(raw_grant_detail_id) للـ idempotency.
- CleanedOpportunity: nullable fields وحالة تنظيف complete/incomplete، مع تخزين الحالة الناقصة دون placeholders. لا ينشأ سجل opportunity لـ invalid/failure.
- جداول core المرجعية: علاقات FK عند المطابقة الموثوقة فقط.

```mermaid
erDiagram
  ScrapeOperation ||--o{ RawGrantDetail : groups
  RawGrantDetail ||--o| OpportunityCleaningState : claimed_by
  RawGrantDetail ||--o| Results : final_result
  RawGrantDetail ||--o| CleanedOpportunity : normalized_as
  Results o|--o| CleanedOpportunity : references
  CleanedOpportunity }o--o{ Countries : eligible_in
  CleanedOpportunity }o--o{ Cities : located_in
  CleanedOpportunity }o--o{ Institutions : provider
  CleanedOpportunity }o--o{ Majors : targets
```

### خطة تكامل البيانات والـ migration

#### أثناء التطوير: قاعدة اختبار مخصصة

1. ينشئ مستودع قاعدة البيانات المركزي migrations additive لمتطلبات Feature 3 على قاعدة الاختبار المخصصة والمعزولة. تحتوي قاعدة الاختبار كل الجداول والعلاقات التي تحتاجها الخدمات الجاري تطويرها، بما فيها الجداول المرجعية المشتركة وResults وحالة claim وتمثيل incomplete بعد اعتمادها.
2. تظل قاعدة الاختبار هي target قاعدة البيانات الوحيد للتطوير والاختبارات التكاملية خلال هذه المرحلة. لا تطبق تغييرات schema المتطورة على قاعدة الإنتاج، ولا تنشئ خدمات Feature 3 مخططاً أو migration stream مستقلاً.
3. ينشر مستودع قاعدة البيانات Prisma Client المطابقة لمخطط الاختبار عبر مساره المركزي؛ تبقى الخدمات مستهلكة للـ client ولا تمتلك صلاحيات DDL.
4. يضاف schema_version صريح إلى JSON في scraping producer ويحدث RawOpportunityPayload validator. تشغل الاختبارات والتجارب الأولية على قاعدة الاختبار فقط، وتنتظر العمليات التي بدأت بعقد scraping القديم قبل تفعيل cleaning عليها.
5. يفعّل التنظيف تدريجياً في قاعدة الاختبار، مع التحقق من uniqueness وFKs ونتيجة لكل raw record وسلامة transaction لكل opportunity واستعادة lease. لا backfill تلقائي لسجلات scraping التاريخية؛ أي معالجة لها تتطلب قراراً وخطة تشغيل منفصلة.

#### بعد اكتمال التطوير: توحيد الإنتاج

6. بعد اكتمال تطوير الخدمات ومراجعة احتياجاتها، يثبت مستودع قاعدة البيانات canonical schema نهائياً شاملاً جميع الخدمات والجداول المرجعية المطلوبة، مع migration stream مركزي واحد.
7. يراجع مالك قاعدة البيانات الفرق بين مخطط الإنتاج الحالي والمخطط النهائي، ويخطط لترحيل البيانات والعلاقات اللازمة. يجب تحديد مصير البيانات الموجودة والـ IDs وقيود FK قبل cutover؛ لا يفترض هذا HLD إسقاط بيانات أو دمجاً آلياً بلا مراجعة.
8. يطبق مخطط الإنتاج النهائي عبر CI والمجرى المركزي بعد اختبارات migration على قاعدة الاختبار، والتحقق من backup/restore وخطة rollback. تنشر Prisma Client المتوافقة ثم تطبيقات الخدمات وفق ترتيب يضمن عدم اعتماد أي إصدار على حقول قبل وجودها.
9. عند الحاجة إلى rolling deployment، تستخدم migrations expand-and-contract: إضافة الحقول/الجداول أولاً، تشغيل نسخ متوافقة، ترحيل/التحقق من البيانات، ثم إزالة الأعمدة القديمة في إصدار لاحق فقط وبعد التأكد من عدم استخدامها.
10. يفعّل cleaning في الإنتاج بعد نجاح migration النهائي ونشر عقد scraping ذي schema_version. لا يوصل إصدار التنظيف إلى قاعدة الإنتاج أثناء تطور schema على قاعدة الاختبار.

#### التراجع والسلامة

في التطوير، يمكن إيقاف trigger أو إعادة إنشاء قاعدة الاختبار وإعادة تطبيق المجرى المركزي؛ لا يؤثر ذلك في الإنتاج. بعد production cutover، يوقف التراجع trigger/workers أولاً ويحافظ على الفرص والنتائج والبيانات الخام. لا تنفذ destructive down migration إذا كانت قد تفقد بيانات أو إذا كانت نسخة خدمة ما زالت تستخدم schema الجديد؛ يعالج الرجوع بإصدار تطبيق متوافق أو migration إصلاحية بعد مراجعة مالك قاعدة البيانات.

هذه الخطة تقلل تغييرات الإنتاج المفاجئة، لكنها لا تضمن عدم الانقطاع عند cutover. يتطلب النشر المتوافق migrations additive وترتيباً مركزياً للإصدارات والتحقق من العملاء والتطبيقات النشطة قبل إزالة أي schema قديم.

## 6. NFRs والحالات الطرفية

### الأداء والتوسع

- لا تفرض هذه الوثيقة أهداف throughput/latency رقمية. تقاس البداية في staging/canary ثم تعتمد أهداف تشغيلية مبنية على حجم العمليات الفعلي.
- يجب اجتياز database readiness check قبل بدء operation وقبل كل claim. عند فشل الاتصال يوقف circuit breaker الحجوزات الجديدة حتى ينجح الفحص مجدداً. `cleaning_worker_concurrency` من جدول `system_settings` عند بدء تشغيل التطبيق (default `4`, range `1–32`) وفق ADR 0002؛ يمكن claim/fetch تدريجياً دون تغيير هوية الدفعة.
- فهارس operation_id، processing_status + lease expiry، وunique raw_grant_detail_id مطلوبة في schema النهائي.
- حد `raw_payload` هو `5,242,880` بايت (5 MB)، وعمق JSON الأقصى `10`، وطول الحقل النصي الأقصى `200,000` حرف، مع إبقاء القراءة/claim تدريجية ضمن operation واحدة.
- لا يستخدم cache مشترك لبيانات المراجع عند الإطلاق؛ تستخدم lookups مفهرسة ويمكن تجميع snapshot في ذاكرة العملية الواحدة. يضاف cache مشترك فقط إذا أظهرت القياسات حاجة إليه.

### الأمن والخصوصية

- raw payload والنصوص والـ diagnostics بيانات غير موثوقة. لا تنفذ cleaning أي network calls أو تفسير تنفيذي للـ HTML.
- لا تسجل payload كاملاً أو بيانات حساسة في logs؛ diagnostics مختصرة ومنقحة.
- لا تعدل بيانات scraping الخام ولا تتجاوز security validation السابقة.
- يستخدم repository أقل صلاحيات DB لازمة للقراءة والclaim والكتابة النهائية. تستخدم المراجعة البشرية آلية التفويض القائمة؛ وتتماشى retention مع سياسة الاحتفاظ للسجلات الخام.

### الإخفاقات والاستعادة

| الإخفاق | الأثر | المعالجة |
| --- | --- | --- |
| عقد/JSON غير صالح أو Phase 2 invalid | لا opportunity | Results failure؛ لا retry تلقائي لمشكلة محتوى. |
| قيمة أو match غير محسوم | استبعاد FK/field وقد يصبح السجل incomplete | حفظ المتاح وdiagnostic؛ يبقى للمراجعة البشرية. |
| crash أثناء التحويل قبل commit | لا نتيجة جزئية | lease تنتهي ويعاد claim والمعالجة من raw payload. |
| worker قديم بعد انتهاء lease | منافسة على سجل واحد | fencing check يرفض finalization القديم. |
| فشل كتابة opportunity أو relation أو Results | سجل غير محفوظ | rollback للمعاملة كلها؛ يعاد finalization لعدد محدود من المرات عند أخطاء DB العابرة فقط (مثل deadlock/serialization/انقطاع مؤقت). لا يعاد خطأ المحتوى، وبعد استنفاد المحاولات تستعيد lease السجل لاحقاً. |
| DB readiness يفشل قبل operation/claim أو ينقطع الاتصال أثناء المعالجة | لا تبدأ حجوزات جديدة؛ والمهام النشطة لا تكمل commit | circuit breaker يوقف claims. تلغي workers مهام الذاكرة فوراً دون زيادة retry_count؛ تترك leases لتنتهي. بعد نجاح readiness check يغلق breaker، ثم تستعيد lease expiry وreconciliation السجلات المنقطعة. |
| commit نجح وفقد worker التأكيد | حالة commit غير معروفة للـ worker | قراءة unique result/opportunity لتأكيد النجاح دون نسخة ثانية. |
| إشارة اكتمال scraping مفقودة أو مكررة | تأخر أو تكرار بدء التنظيف | التكرار آمن عبر claim/idempotency؛ reconciliation scan دوري يجد عمليات scraping المكتملة التي ما زالت تفتقد نتائج نهائية ويعيد استدعاء التنظيف. |
| نتائج ناقصة لبعض سجلات العملية | لا يصدر operation-complete | مراقبة processing/expired claims وإعادة الحجز. |
| فشل تسليم downstream بعد commit | لا تتراجع الفرصة المحفوظة | retry مستقل للتسليم بعد commit دون الاحتفاظ بـ row lock أو lease. |

## 7. الرصد وخطة الإطلاق

### الرصد

مقاييس مقترحة دون أهداف رقمية مختلقة:

- عدد raw records لكل operation وعدد الحالات pending/processing/terminal.
- outcome counts: complete/incomplete/failure لكل operation.
- expired leases، reclaimed records، stale-claim rejections، وidempotency conflicts.
- أخطاء finalization/retries حسب نوعها، والعمليات التي لا تصل إلى الاكتمال.
- reference match/ambiguous/unmatched rates حسب نوع الكيان.
- الزمن من اكتمال scraping إلى أول claim وإلى اكتمال نتائج العملية؛ تجمع baseline في staging/canary، ثم تحدد عتبات التنبيه من القياسات.

حقول logs المنظمة: operation_id، raw_grant_detail_id، source_id، input_contract_version، phase، outcome، failure_code، claim token identifier غير سري، retry_count. لا تسجل payload أو سر claim.

تنبيهات مقترحة: عملية scraping مكتملة بلا تقدم cleaning، leases منتهية بلا استعادة، زيادة persistence failures/incomplete، أو عدم تطابق raw count مع Results. تضبط العتبات بعد baseline التشغيل الأولي.

### النشر والتراجع

- مرحلة التطوير والتجارب الأولية تعمل على قاعدة الاختبار المخصصة فقط. فعّل trigger لعملية محدودة هناك بعد تطبيق migrations ونشر Prisma Client وعقد producer ذي schema_version.
- لا تفعّل cleaning في الإنتاج أثناء تطور schema. يبدأ rollout الإنتاجي بعد اعتماد schema النهائي الشامل لكل الخدمات، تطبيق migration المركزي، نشر Prisma Client والتطبيقات المتوافقة، والتحقق من readiness.
- أوقف التوسع عند partial commit، stale worker commit، سجلات processing عالقة، أو عدم اكتمال حساب نتائج العملية.
- في التطوير، أوقف trigger أو أعد إنشاء قاعدة الاختبار وأعد تطبيق migrations المركزية؛ لا يؤثر ذلك على الإنتاج. بعد production cutover، عطل trigger وworkers واحتفظ بالنتائج والفرص وraw payload؛ لا تحذف نتائج أو تغييرات بشرية ولا تنفذ destructive schema rollback.
- الاستئناف idempotent؛ لا تعاد معالجة بيانات reviewed دون إجراء إعادة مراجعة/reset معتمد.
