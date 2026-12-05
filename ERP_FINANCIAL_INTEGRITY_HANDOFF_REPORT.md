# تقرير تسليم — ERP FULL: Financial Integrity Recovery and Final Remediation

> الغرض من هذا الملف: تمكين أي أداة ذكاء صناعي أخرى من استكمال العمل من نقطة التوقف
> الحالية دون إعادة الاكتشاف، ودون الإخلال بالقيود أو بالتغييرات غير المُلتزمة (_uncommitted_).
> تاريخ التسليم: 2026-12-03. المستودع: `D:\recovers\data\karaj\azad-uae`، الفرع `main`.

---

## 1. الهدف والقيود الحاكمة (لا تُخالَف)

- إكمال "ERP FULL — Financial Integrity Recovery and Final Remediation": استعادة تغطية Wave 8،
  حلّ ADV-55 بشكل صحيح، إصلاح اختبارات التزامن والإسناد (attribution)، تشغيل regressions
  والفحوص الساكنة، ثم إصدار التقرير النهائي.
- **الحفاظ على البنية التجارية القائمة**: العملاء (regular / merchant / partner)، الموردون
  مستقلون، شركاء الشركة مستقلون، الرابط الثنائي الأدوار partner/commission، والإسناد
  المحاسبي عبر مرجع المستند (`reference_type/reference_id`).
- **ممنوع**: إضافة طبقات هوية، أعمدة إسناد GL، إنشاء عميل تلقائي للمورد/الشريك،
  تغييرات مخطط (schema)، migrations، commits، أو نشر (deployment).
- **قاعدة البيانات الوحيدة المسموح بها**:
  `postgresql+psycopg2://postgres@127.0.0.1:55434/azad_ops_audit`.
  لا تلمس `azad_full2026` تحت أي ظرف.
- الحفاظ على كل التغييرات غير المُلتزمة للمستخدم، وعلى اختبارات التشخيص وسجلات التنفيذ.
- **لا ادّعاء اكتمال غير مدعوم**: لا تكتب PASS عامًا ما دامت هناك عيوب أو فجوات.
- المخرج النهائي المطلوب: `ERP_FINANCIAL_INTEGRITY_FINAL_VERIFICATION_REPORT.md`.

---

## 2. البيئة وتشغيل الاختبارات (مهم جدًا)

### 2.1 حالة PostgreSQL
- مجموعة PostgreSQL معزولة أُعيد تهيئتها على **المنفذ 55434**، ترميز **UTF8**، مصادقة `trust`،
  ومستخدم فائق `postgres`.
- مسار البيانات: `C:\Users\azad1\AppData\Local\Temp\opencode\final_verify_pgdata`.
- الثنائيات: `C:\Users\azad1\AppData\Local\Temp\opencode\azad-phase1a\pgsql\bin`
  (فيها `initdb.exe` و `pg_ctl.exe`).
- قاعدة `azad_ops_audit` يُنشئها conftest عند بدء الجلسة ويحذفها عند نهايتها.
- **لا تضبط `PYTEST_KEEP_TEST_DB=1`** — ترك القاعدة يُبقي صفوف الـ FK anchor المُلتزمة
  فيصطدم التشغيل الثاني بـ `tenants_name_key` / `roles_name_key`. كل التشغيلات الناجحة
  كانت بدون هذا المتغير.
- المنفذ 55432(instance `C:/pg_isolated`) كيان مختلف تمامًا، لا يحتوي دور `postgres` — تجاهله.
- إذا انهارت المجموعة، أعد التهيئة بـ `--encoding=UTF8 --locale=C`؛ التهيئة الافتراضية
  LATIN1 تُفشل إدراج الاسم العربي `مرساة` بـ `UnicodeEncodeError`.

### 2.2 نمط الأمر المعتمد (PowerShell)
```powershell
$env:TEST_DATABASE_URL="postgresql+psycopg2://postgres@127.0.0.1:55434/azad_ops_audit"
python -m pytest <paths> -q --tb=short 2>&1 | Select-String -Pattern "passed|failed|ERROR|error"
```
- لا تُعيد توجيه stdout بـ `>` أو `Out-File` إلى ملف ذي ترميز cp1252: سجلات التطبيق عربية
  وتُنتج `UnicodeEncodeError`. الأنبوب عبر `Select-String` يعمل.
- كل تشغيل يستغرق ~1.5–3.5 دقيقة لإعداد الجلسة (alembic + seeding).

---

## 3. ما أُنجز فعليًا (بنتيجة مُقاسة)

| المجال | الملف/المجموعة | النتيجة | ملاحظة |
|---|---|---|---|
| Wave 8 FX | `test_wave8_fx.py` | **20 passed in 109.73s** | ADV-49..ADV-60 (13) + ADV-61..67 (7 مُعاد بناؤها) |
| إسناد GL | `test_gl_partner_attribution.py` | **12 passed in 165.07s** | بعد تصحيح اختباري partner_id |
| المحاسبة التاريخية + التشخيص | `test_historical_reporting.py` + `test_diag_commercial_creation.py` + `test_diag_financial_lifecycle.py` + `test_diag_multiple_roles.py` | **32 passed in 206.12s** | تشغيل واحد بمشاركة جلسة قاعدة البيانات |
| التزامن | `test_concurrent_receipt_allocation.py` | **أُعيد بناؤه، لم يُشغّل بعد** | أمر التشغيل قوطع بطلب المستخدم — انظر §5 |

### 3.1 تفاصيل Wave 8
- ADV-55 صُحّح كتأكيد قديم (outdated assertion): لحساب مدين تاريخي 350 وإيصال 360،
  الصحيح = تسوية العميل 350 + ربح FX 10، **بدون** رصيد عميل صناعي. لم يُغيّر سلوك FX الإنتاجي.
- أُضيفت ADV-61..ADV-67: الدفع الزائد، تخصيص متعدد الفواتير، تسوية بعملة مختلفة،
  رفض سعر صرف غير صالح، rollback ذري، إلغاء/عكس الإيصال، تحصيل/ارتداد الشيك.
- ADV-67 كان يفشل في التشغيل الكامل بسبب تضارب `reference_number` بين الاختبارات؛
  أُصلح باستخدام الرابط الموثوق `sale.payments` (`Payment.sale_id`) بدل البحث بالمرجع،
  وحُذفت عبارات الـ debug. النتيجة 20/20.
- لا يوجد أي دعم في git history لادّعاء "33 test" — كل الـ 5 commits تحتوي نفس الـ 13 اختبارًا.

### 3.2 إصلاحات إنتاجية مطبّقة (تحتاج مراجعة بشرية — غير ملتزمة)
في `services/payment_service.py`:
1. رفض `user_exchange_rate` غير الصالح ( سالب/صفر/غير منتهٍ ) في `create_receipt`.
2. الشيك الذي ينشئه `create_receipt` يحمل الآن `receipt_id`، فيمكن العثور عليه من الإيصال.

### 3.3 إسناد GL — التصحيح المنطقي
- `GLJournalLine.partner_id` يشير إلى جدول **الشركاء/المساهمين** (`partners`)، وليس
  العملاء ولا الموردين؛ `Supplier` ليس لديه `partner_id` أصلًا.
- كان الاختباران `test_pa01_ar_partner_id_attribution` و `test_pa02_ap_partner_id_attribution`
  يؤكدان سلوكًا غير مدعوم بالتصميم. استُبدلا بـ:
  - `test_pa01_ar_document_reference_attribution`
  - `test_pa02_ap_document_reference_attribution`
- يتحققان الآن من السلسلة الموثوقة:
  `GLJournalEntry(reference_type=SALE/PURCHASE, reference_id=...) → Sale.customer_id / Purchase.supplier_id`
  مع تسوية مستقلة لحساب التحكم (AR/AP) مقابل مبلغ المستند، وتوازن كل قيد، وتأكيد أن
  `partner_id` يبقى `NULL` (حماية دلالة المساهمين).

---

## 4. التغييرات التي أجريتها في هذه الجلسة

1. `tests/integration/business_scenarios/test_wave8_fx.py`
   - إزالة debug outputs، واستخدام `sale.payments` كرابط موثوق في ADV-67، وحذف تكرار تأكيد.
2. `tests/integration/business_scenarios/test_gl_partner_attribution.py`
   - تحديث docstring الوحدة، واستبدال اختباري partner_id باختباري الإسناد عبر مرجع المستند.
3. `tests/integration/business_scenarios/test_concurrent_receipt_allocation.py`
   - **استبدال كامل** (كتبته من الصفر بـ `write`)؛ كان 1304 سطرًا من اختبارات وهمية:
     فيxtures غير موجودة (`tenant`، `warehouse`، `customer`)، `uuid4` و `SaleService`
     غير مستوردين، `customer.outstanding_invoices` غير موجود، `Receipt(source_type="manual",
     sale_id=...)` يخالف validator، `@pytest.mark.concurrency` غير مسجّل مع `--strict-markers`.
   - النسخة الجديدة: 12 اختبارًا CA-01..CA-12 بـ **خيوط فعلية متداخلة** (`ThreadPoolExecutor`
     + `Barrier` + `app.app_context()` لكل عامل + `atomic_transaction`)، وبيانات أولية
     تُلتزم قبل بدء العمال، وقراءة الحالة النهائية بـ `expire_all()`.

> كل هذه التغييرات **غير ملتزمة**. لا تُنشئ commit.

---

## 5. المتبقي — بترتيب الأولوية

### 5.1 تشغيل مجموعة التزامن (لم تُشغّل بعد)
الأمر كان قيد التنفيذ وقُطع بطلب المستخدم؛ لا توجد نتائج حتى الآن.
```powershell
$env:TEST_DATABASE_URL="postgresql+psycopg2://postgres@127.0.0.1:55434/azad_ops_audit"
python -m pytest tests/integration/business_scenarios/test_concurrent_receipt_allocation.py -q --tb=short 2>&1 | Select-String -Pattern "passed|failed|ERROR|error|Error|assert"
```
- شغّلها **3 مرات**، ثم شغّل كل المجموعات الإلزامية بترتيبين مختلفين (مثال: ملف التزامن أولًا
  ثم Wave 8، ثم العكس) لتأكيد عدم وجود اعتماد على الترتيب.
- إذا ظهر فشل، حدّد بدقة: هل هو عيب حقيقي في `create_receipt` (غياب قفل صف على `Sale`
  قبل حساب `balance_due` مع تعدد الكُتّاب)، أم مشكلة عزل في الاختبار. **لا تُخفِ العيب**؛
  وثّقه في التقرير النهائي. لا تُضف قفلًا إنتاجيًا بدون مراجعة بشرية.

### 5.2 الفحوص الساكنة (لم تُشغّل)
الحد الأدنى المطلوب صراحةً:
```
ruff check .
ruff format . --check
python scripts/lint/check_service_side_effects.py
python scripts/lint/check_txn_boundaries.py
```
وقائمة `AGENTS.md` الكاملة (مستحسن تشغيلها كلها قبل إعلان الانتهاء):
`mypy . --ignore-missing-imports --no-error-summary --explicit-package-bases`،
`check_templates.py`، `check_strict_i18n.py templates routes`، `check_i18n_untranslated.py`،
`report_catalogue_health.py`، `check_migration_head.py`، `check_tag_shape.py`،
`check_a11y_labels.py`،
`check_inline_assets.py --max-static 50 --max-dynamic 21 --max-inline-scripts 174`،
`check_utility_reachability.py`، `check_css_class_collisions.py`، `check_font_assets.py`،
`check_api_docs.py`، و cspell على القوالب و JS.
> تذكير: `ruff check` ليس البوابة الحقيقية؛ mypy يحجب ما بعده في نفس الـ job.

### 5.3 التقرير النهائي (غير موجود)
أنشئ `ERP_FINANCIAL_INTEGRITY_FINAL_VERIFICATION_REPORT.md`، مع حالة صريحة لكل مجال:
`PASS / PARTIAL PASS / FAIL / NOT EXECUTED`، وأرقام الاختبارات و-original commands،
وقسم للعيوب المفتوحة، وتصنيف التغيير (tenant-scoped / platform-owner-scoped / public).
لا تكتب PASS عامًا قبل إغلاق §5.1 و §5.2 أو توثيقها بوضوح كعيوب مفتوحة.

---

## 6. حقائق تقنية حاسمة (لا تُعيد اكتشافها)

- **الفيxtures المتاحة** في `business_scenarios`: `app`، `db_session`، `client`، `demo_tenant`
  (مع GL chart)، `demo_branch`، `demo_warehouse`، `demo_customer`، `demo_user`،
  `demo_product`، `demo_supplier`، `demo_gl_accounts`، `scenario_customer`، `ledger`،
  `stocked_product`، `pos_cashier`، `till_open`. **لا يوجد** `tenant`/`warehouse`/`customer`.
- `db_session` يغلّف `session.begin_nested()` (SAVEPOINT) — الاستدعاء اليدوي لـ `rollback()`
  في منتصف الاختبار يدمر الـ savepoint. استخدم خيوطًا منفصلة للالتزام/التراجع.
- **`PaymentService.create_receipt(payment_data)`** يأخذ قاموسًا واحدًا. المفاتيح:
  `customer_id`، `amount`، `currency`، `payment_method`، `user_exchange_rate`،
  `reference_number`، `branch_id`، `allocate_to_sales` (قاموس `{sale_id: amount}`)،
  و للشيك `cheque_number` + `cheque_date` + `bank_name` (إلزاميان).
- `receipt_unallocated_base(receipt, payments, *, tenant_id=None)` **حساب فقط** لا يثبّت شيئًا.
  `get_customer_balance_scoped(customer_id, branch_id=None, tenant_id=None)` يُعيد `Decimal`
  (موجب = رصيد دائن للعميل).
- `get_unpaid_sales(customer)` بديل `customer.outstanding_invoices` غير الموجود؛
  `Sale.payments` بديل `invoice.receipts` غير الموجود.
- `Customer.balance` عمود sub-ledger مخزّن (ليس مشتقًا من GL): positive = دائن.
- **قيود `Receipt`**: `source_type` ∈ {sale, manual, refund, adjustment, other}؛
  إذا وُجد `sale_id` يجب أن يكون `source_type` ∈ {sale, refund, adjustment} وأن يساوي `source_id`؛
  `payment_method` ∈ {cash, card, bank_transfer, cheque, e_wallet}.
- أنماط التزامن العاملة في المستودع: `tests/integration/test_stock_concurrency_guard.py`،
  `test_gl_posting_concurrency.py`، `test_sales_concurrency_load.py` — كلها تستخدم
  `with app.app_context():` داخل العامل و `Barrier`.
- تصنيف `@pytest.mark.concurrency` **غير مسجّل** في `pytest.ini` (يوجد `--strict-markers`)؛
  النسخة الجديدة من ملف التزامن لا تستخدمه.

---

## 7. حالة Git ونقاط حذر

- `git status --short` يُظهر ~50 ملفًا معدّلًا وملفات جديدة غير متتبّعة (منها كل ملفات
  الاختبارات الإلزامية وتقارير سابقة). **كلها تغييرات المستخدم/الجلسة — لا تحذفها ولا تلتزمها.**
- `services/payment_service.py` و `models/sale.py` وغيرها من ملفات الإنتاج معدّلة؛
  إصلاحات FX/الشيك تحتاج مراجعة بشرية قبل أي نشر.
- لا توجد عملية pytest معلّقة من أمر التزامن المقطوع (تحقّق من `Get-CimInstance Win32_Process -Filter "name='python.exe'"`؛
  العمليات الموجودة تعود لمشروعات أخرى).
- التقارير السابقة `ERP_FINANCIAL_REGRESSION_RECOVERY_REPORT.md` وغيرها تصف العيوب **قبل**
  الإصلاح؛ لا تعتمد على أرقامها كحالة حالية.
