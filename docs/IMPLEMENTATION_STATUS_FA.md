# وضعیت اجرایی بازنویسی Paida2

آخرین به‌روزرسانی: این سند با هر فاز مهم باید اصلاح شود.

## اصول قطعی
- Paida2 بازنویسی مستقل و از صفر است.
- از Paida هیچ دیتابیس، رکورد، URL، فایل داده، index، backup، artifact یا دادهٔ زنده‌ای وارد نشده و نباید وارد شود.
- هیچ فرمان یا قابلیت انتقال/مهاجرت از Paida وجود ندارد.
- Paida فقط مرجع مطالعهٔ read-only باقی می‌ماند.
- هیچ انتخاب فناوری قدیمی الزام‌آور نیست.

## پیاده‌سازی موجود در مخزن

| حوزه | وضعیت کد | توضیح |
| --- | --- | --- |
| Storage | پیاده‌سازی اولیه | DB مستقل Paida2، schema شماره‌دار، single connection mutex، صف crawl و داده صفحات/رسانه |
| Backup/restore | پیاده‌سازی اولیه | backup اتمیک و integrity check؛ restore به دایرکتوری جدید؛ ایندکس مشتق‌شده بازسازی می‌شود |
| Crawl | پیاده‌سازی اولیه | HTTP(S)، محدودیت اندازه/زمان، SSRF guard، robots، retry، redirect صف‌شده، sitemap و fairness میزبان |
| Process | پیاده‌سازی اولیه | یک parse برای متن، لینک و media metadata؛ استخراج تاریخ انتشار |
| Persian | پیاده‌سازی اولیه | نرمال‌سازی حروف/اعداد، نیم‌فاصله، ریشه‌یابی محافظه‌کارانه و استثناها |
| Date/news | پیاده‌سازی اولیه | parser شمسی/میلادی، metadata و JSON-LD، endpoint خبر با boost تازگی |
| Index | پیاده‌سازی اولیه | Tantivy، index مشترک وب و رسانه، index افزایشی و بازسازی در صورت ناسازگاری schema |
| Rank | بخشی پیاده‌سازی شده | quality/spam features، SimHash، near-duplicate helper و host-graph helper؛ اتصال end-to-end همه سیگنال‌ها هنوز باید تکمیل و سنجیده شود |
| API/UI | پیاده‌سازی اولیه | وب، خبر، تصویر، ویدئو، health، admin control و UIهای جست‌وجو/مدیریت |
| Admin | پیاده‌سازی اولیه | token یک‌بارساخت با hash، کنترل شروع/توقف موتور |
| Eval/Bench | پیاده‌سازی اولیه | ارزیابی و benchmark مصنوعی از CLI؛ نتایج باید از CI و سخت‌افزار مقصد ثبت شوند |
| Deployment | پیاده‌سازی اولیه | systemd، installer/update/rollback script و Release workflow برای Linux x86_64 |

## هنوز اثبات نشده یا تکمیل نشده

1. **CI آخرین commit:** باید آخرین workflow run روی آخرین SHA از format، clippy، test، release build، synthetic eval و synthetic benchmark با موفقیت عبور کند.
2. **انتخاب فناوری نهایی:** SQLite و Tantivy در حال حاضر baseline پیاده‌سازی‌اند، نه برندهٔ قطعی. مقایسهٔ عملی با PostgreSQL و دست‌کم یک جایگزین index باید روی سخت‌افزار ثابت ثبت شود.
3. **رتبه‌بندی نهایی:** graph و duplicate helpers باید به مسیر ingest/search متصل شوند و با ablation روی corpus مستقل ارزیابی شوند.
4. **Crawl throughput:** اجرای موازی با حد concurrency و backpressure هنوز نیازمند تکمیل و benchmark است؛ fairness میزبان به‌تنهایی معیار throughput نیست.
5. **پایداری ۷۲ ساعته:** هنوز روی VPS واقعی اجرا نشده است.
6. **بازیابی:** backup/restore خودکار باید در یک محیط مستقل به‌صورت عملی بازیابی و جست‌وجوی مجدد از DB تأیید شود.
7. **امنیت استقرار:** reverse proxy/TLS، firewall، rate limiting لبه و تنظیم دقیق منابع VPS باید در مقصد انجام و بررسی شود.
8. **Release:** workflow بستهٔ Linux x86_64 را آماده می‌کند، اما تا عبور CI نهایی tag/Release واقعی منتشر نشده است.

## معیار نهایی تکمیل
Paida2 زمانی کامل اعلام می‌شود که تمام موارد بالا با لینک commit، CI run، benchmark report و گزارش تست بازیابی اثبات شده باشند؛ نه صرفاً به‌خاطر وجود فایل یا قابلیت در کد.
