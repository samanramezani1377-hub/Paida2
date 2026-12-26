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
| Rank | جزئی و نیازمند تکمیل | quality/spam، SimHash، duplicate helper و graph helper؛ همه سیگنال‌ها end-to-end تنظیم نشده‌اند |
| API/UI | API async اولیه | وب، خبر، تصویر، ویدئو، health، readiness و کنترل admin |
| Backup/restore | پیاده‌سازی اولیه PostgreSQL | custom-format dump و restore فقط به دیتابیس خالی Paida2 |
| Deployment | زیرساخت اولیه | Docker Compose برای PostgreSQL/Vespa/TEI؛ systemd برای app و infrastructure |
| Eval/Bench | smoke test مصنوعی | فقط analyzer/preprocessing را می‌سنجد؛ benchmark واقعی Vespa/PostgreSQL نیست |

## اعتبارسنجی موردنیاز
1. **CI آخرین commit:** format، clippy، test، release build و smoke test باید روی آخرین SHA سبز شوند.
2. **Vespa واقعی:** deploy application package، feed، delete، BM25/vector/hybrid و readiness باید با سرویس اجراشده تأیید شوند.
3. **PostgreSQL:** آزمون یکپارچهٔ schema، queue leasing، outbox و backup/restore روی PostgreSQL واقعی.
4. **Ranking:** authority graph و duplicate suppression باید end-to-end متصل و با ablation سنجیده شوند.
5. **Crawl throughput:** parallelism کنترل‌شده و backpressure نیازمند benchmark است.
6. **Persian quality:** query set برچسب‌خورده و مستقل برای nDCG/MRR/hit@10 لازم است.
7. **Reliability:** restart/crash tests، backup/restore عملی و ۷۲ ساعت soak روی VPS لازم است.
8. **Release:** تا سبز شدن CI و تست یکپارچه، tag یا Release واقعی منتشر نشود.

## معیار نهایی تکمیل
Paida2 زمانی کامل است که تست‌های خودکار، feed/search end-to-end، benchmarkهای قابل تکرار، بازیابی DB و rebuild Vespa و اجرای پایدار روی سخت‌افزار مقصد با شواهد commit/run/report تأیید شده باشند.
