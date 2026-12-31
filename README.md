# Paida2

بازنویسی مستقل موتور جست‌وجوی Paida با تمرکز بر جست‌وجوی فارسی، کیفیت رتبه‌بندی، سرعت، امنیت و قابلیت نگهداری.

> **Paida2 پروژه مهاجرت نیست. هیچ دیتابیس، رکورد، فایل داده، index، backup، Artifact یا وضعیت عملیاتی از Paida به این مخزن منتقل نمی‌شود.** Paida فقط مرجع read-only برای شناخت قابلیت‌ها است.

## معماری مصوب
- **Vespa**: موتور جست‌وجوی متن و بردار، BM25، HNSW و hybrid ranking.
- **PostgreSQL 19**: مرجع قطعی داده صفحات، صف crawl، hostها، لینک‌ها، robots و outbox.
- **SQLx async**: دسترسی Rust و connection pool.
- **multilingual E5-small**: embedding چندزبانه ۳۸۴بعدی، از طریق Hugging Face TEI.
- **Rust / Tokio / Axum**: crawler، API و مدیریت سرویس.

PostgreSQL برای تراکنش‌های عملیاتی انتخاب شده و Vespa فقط projection قابل‌بازسازی جست‌وجو است. هیچ ادعای سرعت یا کیفیت نهایی بدون benchmark روی workload و سخت‌افزار یکسان ارائه نمی‌شود.

## نصب و پیش‌نیاز
استقرار فعلی Linux x86_64 است و به Docker Compose v2، Vespa CLI و PostgreSQL client tools نیاز دارد. راهنمای کامل در docs/DEPLOYMENT_OPERATIONS_FA.md است.

## اسناد
- docs/INDEPENDENT_REBUILD_POLICY_FA.md
- docs/PLAN_FA.md
- docs/SOURCE_MAP_FA.md
- docs/NETWORK_OUTAGE_RESILIENCE_FA.md — الزام عدم وابستگی runtime به اینترنت بین‌الملل و آزمون پذیرش آفلاین
- docs/DEPLOYMENT_OPERATIONS_FA.md
- docs/EXECUTION_BOUNDARIES_FA.md — تفکیک مسئولیت GitHub Actions و VPS، سیاست منابع و شکاف‌های اجرایی
- docs/BENCHMARK_PROTOCOL_FA.md
- docs/CAPABILITY_CATALOG_FA.md
- docs/ACCEPTANCE_MATRIX_FA.md
- docs/TECHNOLOGY_EVALUATION_FA.md
- docs/METHOD_B_DIRECT_ANSWER_ARCHITECTURE_FA.md — معماری مصوب Method B برای Direct Answer، مدل E5 مشترک و ثابت، APIهای جدا و سیاست آموزش طبقه‌بند سبک
- docs/IMPLEMENTATION_STATUS_FA.md

## اعتبارسنجی
smoke testهای CI فعلاً نرمال‌سازی/پیش‌پردازش فارسی را بررسی می‌کنند. برای اعلام production-ready هنوز feed/search واقعی Vespa، آزمون PostgreSQL چند worker، benchmark و ارزیابی relevance، backup/restore و soak test لازم است.
