# ماتریس پذیرش و تست Paida2

این تست‌ها قرارداد کیفیت پیاده‌سازی مستقل‌اند. همه fixtureها synthetic یا مستقل و مجاز هستند. استفاده از database، artifact، index، URL corpus یا backup واقعی Paida ممنوع است.

| شناسه | قابلیت | تست اجباری | معیار قبولی |
|---|---|---|---|
| T-FA-01 | Persian normalization | Arabic/Persian ي/ی، ك/ک، ارقام، نیم‌فاصله | نتایج مورد انتظار یکسان؛ واژه‌های مستقل ادغام نشوند |
| T-FA-02 | query expansion | surface form و compound | recall بهتر بدون افزایش بی‌رویه false positive |
| T-CR-01 | URL canonicalization | tracking params، fragment، default port | canonical ثابت و idempotent |
| T-SEC-01 | SSRF | IPv4/IPv6 private، loopback، link-local، multicast | همه مقصدهای ممنوع reject |
| T-SEC-02 | DNS/redirect | mixed public/private DNS و redirect به IP خصوصی | هر hop مجدداً اعتبارسنجی؛ درخواست به مقصد ممنوع صفر |
| T-ROB-01 | robots | allow/disallow، wildcard، delay، cache | رفتار مطابق policy مستند |
| T-CR-02 | politeness | چند host با latency و queue متفاوت | هیچ host از rate cap عبور نکند؛ fairness حفظ شود |
| T-CR-03 | retry | 429 Retry-After، 5xx، timeout | backoff bounded؛ hostهای سالم متوقف نشوند |
| T-PR-01 | parser | charset فارسی، boilerplate، canonical، robots | فیلدهای اصلی با precision هدف استخراج شوند |
| T-MD-01 | media metadata | og:image، srcset، JSON-LD video | فقط metadata؛ فایل asset دانلود نشود |
| T-DUP-01 | duplicate | exact و near duplicate، negative pairs | precision/recall و هزینه گزارش شود |
| T-SP-01 | anti-spam | spam fixture و خبر مشروع مشابه | false-positive پایین؛ score explainable |
| T-RK-01 | ranking | ablation relevance/freshness/authority | MRR و nDCG از baseline synthetic افت نکند |
| T-IX-01 | incremental index | create/update/delete | تغییر در SLO freshness قابل جست‌وجو شود |
| T-API-01 | API | validation، pagination، malformed query | قرارداد پایدار و خطای کنترل‌شده |
| T-API-02 | load | query concurrency در ingest هم‌زمان | p95 در بودجه تعریف‌شده |
| T-ADM-01 | security | auth، RBAC، CSRF/session، audit | بدون مسیر مدیریتی ناشناس |
| T-OPS-01 | crash recovery | kill در batch/write/index commit | DB قابل بازشدن و index قابل بازسازی |
| T-OPS-02 | backup/restore | backup و restore دیتابیس synthetic جدید | integrity check و parity بعد restore |
| T-OPS-03 | disk pressure | کمبود فضای دیسک در ingest/backup | crawl متوقف/محدود؛ search حفظ؛ backup قبلی سالم |
| T-OPS-04 | offline | منع خروجی به API خارجی | API/search روی داده local بدون اینترنت خارجی کار کند |
| T-OPS-05 | soak | 72h synthetic crawl + queries | بدون leak/queue runaway، health پایدار و error budget رعایت شود |

## معیارهای عملکردی اولیه
اهداف نهایی باید پس از baseline روی runner و سخت‌افزار هدف تثبیت شوند. هدف اولیه مستندشده: p95 جست‌وجوی داخلی زیر 100ms در workload مرجع. اعداد تاریخی MRR/hit@10 قدیمی صرفاً مرجع نظری‌اند و نباید با داده‌های قدیمی برای تست Paida2 وارد شوند.

## تفکیک نتیجه
- PASS: تست اجرا شده و معیار ثبت‌شده را گذرانده.
- FAIL: تست اجرا شده و معیار را نگذراند.
- NOT RUN: زیرساخت یا پیاده‌سازی هنوز موجود نیست.
- BLOCKED: پیش‌نیاز خارجی/دسترسی لازم موجود نیست.

هیچ تستی به‌عنوان PASS گزارش نشود مگر CI یا benchmark واقعاً آن را اجرا کرده باشد.
