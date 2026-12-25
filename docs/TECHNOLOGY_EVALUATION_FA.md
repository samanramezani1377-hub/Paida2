# ارزیابی فناوری برای Paida2

## اصل ارزیابی
این سند انتخاب نهایی را با ادعای benchmark نشده اشتباه نمی‌گیرد. تا زمانی که workload یکسان، corpus یکسان، سخت‌افزار یکسان و سنجه‌های ثبت‌شده وجود نداشته باشد، ادعای «سریع‌تر/کم‌مصرف‌تر» مجاز نیست. نسخه اول با interfaceهای قابل تعویض طراحی می‌شود تا benchmark بتواند انتخاب را تغییر دهد.

## workload مبنا
مشخصات محصول قدیمی از حدود ۲ میلیون صفحه و ۱۲ میلیون URL شناخته‌شده صحبت می‌کند؛ این اعداد فقط برای طراحی workload آزمایش‌اند، نه داده یا ورودی Paida2. سناریوی هدف اولیه: Linux، حدود ۴ vCPU و ۸ GiB RAM (فرض سند قبلی، نه مشخصات تأییدشده سرور)، دیسک SSD/NVMe، یک node و هم‌زمانی جست‌وجو با ingest.

سنجه‌ها: p50/p95/p99 search latency، QPS در concurrencyهای 1/8/32، ingest docs/sec، update/delete throughput، RAM steady/peak، index/database bytes per document، startup/recovery time، correctness، MRR/nDCG@10/hit@10 و زمان visibility تغییرات.

## پایگاه داده عملیاتی

### SQLite (WAL)
مزایا: embedded، بدون process جدا، عملیات ساده، SQL کامل و مناسب برای یک VPS. WAL اجازه می‌دهد readerها هم‌زمان با writer کار کنند، اما در هر لحظه تنها یک writer فعال است و WAL به فایل‌سیستم محلی نیاز دارد. این محدودیت برای طراحی تک‌نویسنده با batch transaction قابل‌قبول است، اما باید در بار واقعی سنجیده شود.
ریسک/محدودیت: contention نویسنده، checkpoint و transactionهای طولانی، WAL growth و قابلیت scale-out محدود.
منبع: مستند رسمی SQLite WAL.

### PostgreSQL
مزایا: MVCC، concurrency قوی‌تر برای چند session و جداسازی reader/writer با snapshot؛ SQL بالغ، indexهای متنوع و عملیات مناسب‌تر برای توسعه چند worker.
هزینه: process/service مستقل، RAM و عملیات نگهداری بیشتر؛ هزینه واقعی روی corpus و workload موردنظر باید سنجیده شود.
منبع: مستند رسمی PostgreSQL MVCC.

### redb / RocksDB
redb یک embedded ACID key-value store با B-tree copy-on-write و پشتیبانی از transaction/MVCC است؛ اما SQL نیست و queryهای رابطه‌ای/گزارش‌گیری و مدل entityها باید در برنامه بازسازی شود. RocksDB یک key-value LSM engine است و می‌تواند throughput بالایی داشته باشد، ولی هزینه compaction، write amplification، مدیریت schema و ساختن query layer را اضافه می‌کند. این‌ها گزینه جایگزین SQL در workload key-value هستند، نه برنده قطعی یک دیتابیس relational.
منبع redb: مستندات رسمی و crates.io.

### تصمیم فعلی
**هیچ برنده عملکردی اعلام نمی‌شود.** برای اجرای نمونه اول، repository interface مستقل از SQL و تست workload اضافه می‌شود. SQLite و PostgreSQL باید با schema منطقی هم‌ارز و dataset مصنوعی سنجیده شوند. انتخاب نهایی براساس p95، throughput ingest، peak RAM، حجم دیسک و recovery است. اگر PostgreSQL به‌طور معنادار بهتر باشد و هزینه عملیاتی‌اش با هدف استقرار سازگار باشد، جایگزین SQLite می‌شود. اگر SQLite با writer واحد به SLO برسد، سادگی عملیاتی دلیل نگه‌داشتنش است، نه وفاداری به Paida.

## موتور جست‌وجو و ایندکس

### Tantivy
کتابخانه full-text جست‌وجوی Rust با BM25، incremental indexing، mmap و analyzer/tokenizer قابل‌سفارشی‌سازی است. tokenizer پیش‌فرض انگلیسی‌محور است؛ بنابراین نرمال‌سازی و tokenizer فارسی باید مستقل و با تست انجام شود. Commit و reload reader روی زمان دیده‌شدن تغییر اثر دارد.
منبع: مستندات رسمی crate Tantivy و tokenizer.

### Manticore Search
سرویس search با real-time table، full-text ranking، attributes، tokenization و امکانات query/analytics. یک جایگزین جدی برای benchmark end-to-end است؛ مزیت آن قابلیت‌های آماده و real-time است، هزینه آن process و عملیات جدا و wire/API coupling است.
منبع: Manticore Search Manual.

### تصمیم فعلی
Tantivy فقط candidate داخلی اولیه است، نه انتخاب نهایی. یک interface `SearchBackend` تعریف می‌شود تا Tantivy و Manticore روی یک corpus/query set یکسان مقایسه شوند. benchmark باید indexing، incremental update، delete، fresh visibility، top-k latency و RAM را بسنجد. معیار اصلی search quality است، نه صرفاً سریع‌ترین microbenchmark.

## زبان و runtime

Rust با Tokio/Axum انتخاب اولیه است چون مرجع رفتاری موجود هم Rust بوده، اکوسیستم async/network و performance مناسبی دارد و امکان ساخت یک باینری قابل‌استقرار را می‌دهد. این انتخاب مانع جایگزینی مؤلفه مستقل با سرویس خارجی نیست، اما بازنویسی کل محصول به زبان دیگر باید دلیل قابل‌اندازه‌گیری داشته باشد.

## Parser و استخراج
`scraper`/HTML5 parser برای prototype مناسب است. باید در benchmark با parserهای کم‌هزینه‌تر و fixtureهای خراب/فارسی مقایسه شود. مهم‌تر از انتخاب crate، یک‌بار parse کردن هر پاسخ و استخراج یکپارچه متن/لینک/media است.

## طراحی تست فناوری
- benchmark فقط از داده synthetic تولیدشده و seed ثابت استفاده می‌کند.
- profile جدا برای SQLite و PostgreSQL؛ مقایسه SQL با dataset هم‌ارز.
- profile جدا برای Tantivy و Manticore؛ query set و analyzer یکسان یا تفاوت analyzer به‌وضوح گزارش شود.
- cold/warm cache مجزا؛ runهای تکراری، median و p95؛ ثبت نسخه، CPU flags و تنظیمات.
- تست‌ها زیر بار crawl + search هم‌زمان نیز اجرا شوند.
- CI correctness را enforce می‌کند؛ benchmark performance baseline را گزارش می‌کند و تنها با runner پایدار، regression threshold فعال می‌شود.

## منابع رسمی
- SQLite WAL: https://www.sqlite.org/wal.html
- PostgreSQL MVCC: https://www.postgresql.org/docs/16/mvcc-intro.html
- Tantivy: https://docs.rs/tantivy/latest/tantivy/
- Tantivy tokenizer: https://docs.rs/tantivy/latest/tantivy/tokenizer/
- Manticore: https://manual.manticoresearch.com/
- redb: https://github.com/cberner/redb
