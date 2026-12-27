# وضعیت اجرایی بازنویسی Paida2

## اصول قطعی
- Paida2 بازنویسی مستقل و از صفر است.
- از Paida هیچ دیتابیس، رکورد، URL، فایل داده، index، backup، artifact یا دادهٔ زنده‌ای وارد نشده و نباید وارد شود.
- هیچ فرمان یا قابلیت انتقال/مهاجرت از Paida وجود ندارد.
- Paida فقط مرجع مطالعهٔ read-only باقی می‌ماند.
- تمام fixtureها و benchmarkهای این پروژه مصنوعی و مستقل هستند.

## وضعیت پیاده‌سازی
| حوزه | وضعیت کد | توضیح |
|---|---|---|
| Operational storage | پیاده‌سازی اولیه PostgreSQL | SQLx async pool؛ schema مستقل؛ queue claims با FOR UPDATE SKIP LOCKED؛ host/page/link/robots/media |
| Search engine | اتصال اولیه Vespa | BM25 + vector HNSW + hybrid rank profile؛ application package؛ feed و query REST |
| Semantic retrieval | اتصال اولیه | TEI + intfloat/multilingual-e5-small، بردار ۳۸۴بعدی، prefix query/passage |
| Reliability | الگوی outbox اولیه | PostgreSQL truth؛ Vespa projection؛ acknowledgement بعد از feed؛ feedهای idempotent |
| Crawl | async اولیه | SSRF guard، robots، retry، sitemap، page extraction و media metadata |
| Persian | پیاده‌سازی اولیه | نرمال‌سازی، نیم‌فاصله، ریشه‌یابی محافظه‌کارانه و استثناها |
| Date/news | پیاده‌سازی اولیه | Jalali/Gregorian parsing، metadata، JSON-LD، endpoint خبر |
| API/UI | API async اولیه | وب، خبر، تصویر، ویدئو، health، readiness و کنترل admin |
| Backup/restore | پیاده‌سازی اولیه PostgreSQL | custom-format dump و restore فقط به دیتابیس خالی Paida2 |
| Deployment | زیرساخت اولیه؛ آفلاین‌پذیری تأییدنشده | Docker Compose برای PostgreSQL/Vespa/TEI؛ systemd برای app و infrastructure؛ installer/updater و دریافت image/model هنوز وابستگی خارجی دارند |
| GitHub initial builder | بهینه‌سازی اولیه و قابل‌بازیابی | Batch/Worker تطبیقی بر اساس CPU/RAM/disk؛ pipeline محدود Embedding/Feed؛ زمان‌های مرحله‌ای؛ cache منبع، PostgreSQL و Vespa با checkpoint نسخه‌دار؛ فقط ubuntu-latest رایگان |
| Rank | اتصال end-to-end سیگنال‌های اصلی | content spam/quality، known-spam host، host trust، direct inbound authority، freshness، SimHash/duplicate و site diversity در Page؛ spam/trust/authority، exact URL dedupe و site diversity در Media؛ graph PageRank، diagnostics و evaluation هنوز باز هستند |
| Eval/Bench | smoke test مصنوعی | تست‌های سیگنال Ranking اضافه شده‌اند؛ هنوز مجموعهٔ Persian query/result برچسب‌خورده، nDCG/MRR/Recall و ablation واقعی وجود ندارد |

## تاب‌آوری قطع اینترنت بین‌الملل
- الزام معماری و ماتریس پذیرش در `docs/NETWORK_OUTAGE_RESILIENCE_FA.md` ثبت شده است.
- بررسی فعلی نشان می‌دهد نصب و اجرای آفلاین هنوز اثبات نشده: دانلود Release از GitHub، imageهای Docker و مدل Hugging Face باید از قبل به‌صورت محلی آماده شوند؛ installer/updater آفلاین هنوز پیاده‌سازی نشده‌اند.
- تا اجرای موفق آزمون قطع کامل اینترنت روی VPS، پروژه نباید آفلاین‌پذیر یا مستقل از اینترنت بین‌الملل اعلام شود.

## تحویل GitHub به VPS
- Issue مربوط به طراحی و تکمیل handoff نسخه‌دار GitHub-to-VPS هنوز در GitHub ثبت نشده است؛ این مورد را نباید انجام‌شده تلقی کرد.
- طبق درخواست مالک پروژه، هیچ installer، deploy، اتصال یا تغییر در روش تحویل VPS در این مرحله انجام نمی‌شود.

## اعتبارسنجی موردنیاز
1. **CI آخرین commit:** format، clippy، تست‌های واحد/یکپارچه، Python/workflow contract tests و release build روی SHA `498de456` همگی سبز شده‌اند.
2. **Vespa واقعی:** deploy application package، feed، delete، BM25/vector/hybrid و readiness باید با سرویس اجراشده تأیید شوند.
3. **PostgreSQL:** آزمون یکپارچهٔ schema، queue leasing، outbox و backup/restore روی PostgreSQL واقعی.
4. **Ranking:** content spam/quality، host trust، direct inbound authority، freshness و duplicate suppression به مسیر Page/Media وصل شده‌اند؛ PageRank/graph propagation، diagnostics و ablation هنوز باید تکمیل شوند.
5. **Crawl throughput:** parallelism کنترل‌شده و backpressure نیازمند benchmark است.
6. **Persian quality:** query set برچسب‌خورده و مستقل برای nDCG/MRR/hit@10 لازم است.
7. **Reliability:** restart/crash tests، backup/restore عملی و ۷۲ ساعت soak روی VPS لازم است.
8. **Release:** تا سبز شدن CI و تست یکپارچه، tag یا Release واقعی منتشر نشود.

## معیار نهایی تکمیل
Paida2 زمانی کامل است که تست‌های خودکار، feed/search end-to-end، benchmarkهای قابل تکرار، بازیابی DB و rebuild Vespa و اجرای پایدار روی سخت‌افزار مقصد با شواهد commit/run/report تأیید شده باشند.
