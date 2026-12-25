# پروتکل ارزیابی و انتخاب فناوری

## اصل

هیچ تصمیمی درباره برتری موتور index یا DB صرفاً از روی شهرت، مستندات بازاریابی یا اعداد سخت‌افزار متفاوت گرفته نمی‌شود. ابتدا workload هدف تعریف و سپس گزینه‌ها روی corpus و محیط ثابت آزمایش می‌شوند.

## معیارها

### کیفیت retrieval
- Hit@10
- MRR@10
- nDCG@10 در صورت وجود graded relevance
- نرخ false positive برای near-duplicate و spam
- ارزیابی جداگانهٔ queryهای فارسی دارای نیم‌فاصله، شکل‌های عربی/فارسی، جمع، صرف فعل و واژه‌های استثنا

### سرعت و منابع
- ingest documents/sec
- index build/update throughput
- query p50/p95/p99
- peak RSS و CPU
- حجم DB و index
- write amplification و latency هنگام هم‌زمانی crawl و search
- مدت recovery پس از kill ناگهانی

## دادهٔ آزمایش

- CI فقط از fixture و corpus مصنوعی versioned استفاده می‌کند.
- هیچ artifact، dump، DB، URL set یا index از Paida وارد benchmark نمی‌شود.
- نتایج تاریخی گزارش‌شده از Paida صرفاً مرجع توصیفی هستند؛ baseline قابل‌مقایسه محسوب نمی‌شوند مگر corpus و روش ارزیابی مستقل و مجاز ایجاد شده باشد.

## کاندیداهای فناوری

- DB: SQLite bundled (baseline عملیاتی فعلی)، PostgreSQL، و موتورهای embedded مثل redb/RocksDB در صورت توجیه workload.
- Search index: Tantivy (baseline اجرایی فعلی)، Manticore Search یا گزینه‌های دیگر که شرایط استقرار و مجوزشان بررسی شود.
- Parser: scraper/HTML5 parser فعلی، در برابر گزینه‌های کم‌مصرف‌تر.
- Network: reqwest/rustls فعلی با SSRF hardening و بررسی جایگزین‌ها بر اساس throughput و مصرف RAM.

این فهرست نتیجهٔ انتخاب نهایی نیست؛ صرفاً نامزدهای بررسی است. انتخاب باید پس از benchmark end-to-end و روی سخت‌افزار هدف انجام شود.

## نتیجهٔ فعلی

نسخهٔ اولیه برای سرعت توسعه و آزمایش از SQLite و Tantivy استفاده می‌کند. این انتخاب **موقت** است و ادعای برتری قطعی نسبت به PostgreSQL یا Manticore نیست. پیش از تثبیت معماری production باید حداقل یک benchmark کنترل‌شده برای گزینه‌های جایگزین ثبت شود.
