# کاتالوگ قابلیت‌ها و اهداف Paida

**نقش این سند:** specification رفتاری برای ساخت Paida2 از صفر. مرجع مطالعه، commit اولیه `ef6c6fc` از Paida در شاخه main است. این سند هیچ دستور انتقال کد یا داده‌ای نیست.

## 1) هدف محصول

ساخت موتور جست‌وجوی مستقل وب فارسی/ایرانی که:
- صفحات عمومی وب را کشف و دریافت کند.
- متن و metadata قابل‌جست‌وجو را استخراج کند، بدون آرشیو کردن HTML کامل یا فایل رسانه.
- جست‌وجوی محلی سریع و مستقل از APIهای موتورهای جست‌وجوی خارجی ارائه کند.
- در شبکه‌های داخلی و حتی با قطع اینترنت بین‌الملل، داده ایندکس‌شده و سرویس جست‌وجو را حفظ کند.
- منابع CPU/RAM/دیسک و فشار روی سایت‌های مقصد را کنترل کند.

تبلیغات، اپ موبایل، آرشیو/مرورگر داخلی و استفاده اجباری از LLM در نسخه اول خارج از محدوده‌اند.

## 2) کاتالوگ قابلیت‌ها

### CAP-SEARCH: جست‌وجوی صفحات وب
**هدف:** بازیابی صفحه‌های مرتبط با query، با تمرکز بر فارسی و کیفیت نتیجه.
- پشتیبانی از عنوان، متن اصلی، توضیح و دامنه.
- query چندواژه‌ای، عبارت، تطبیق ناقص کنترل‌شده و فیلتر دامنه.
- صفحه‌بندی پایدار، snippet نزدیک به termهای matchشده و عنوان/URL امن.
- محدودیت سلطه یک میزبان: تنوع نتایج باید قابل تنظیم و در صفحات مختلف پایدار باشد.
- کنترل تعداد نتیجه، اندازه query، concurrency و rate limit.
- جست‌وجوی خبر به‌عنوان نوع جست‌وجو با سیگنال تاریخ انتشار و تازگی.
- index update باید incremental باشد؛ حذف/تغییر سند بدون rebuild کامل corpus منعکس شود.
**معیار پذیرش:** relevance روی query set نسخه‌بندی‌شده (MRR، hit@10/nDCG@10)، p50/p95، زمان ingest-to-search و نسبت خطای API.

### CAP-FA: نرمال‌سازی و پردازش فارسی
**هدف:** جست‌وجوی یکسان برای املای معادل، بدون ادغام واژه‌های متفاوت.
- یکسان‌سازی حروف عربی/فارسی (ي/ی، ك/ک)، ارقام عربی/فارسی/لاتین و علائم.
- مدیریت نیم‌فاصله، فاصله، punctuation و متن ترکیبی فارسی/لاتین.
- تولید surface formها و compound partها برای بازیابی بهتر.
- ریشه‌یابی/پسوندزدایی تنها در صورت سودمندی اثبات‌شده؛ واژه‌های استثنا نباید اشتباه شکسته شوند.
- حفظ فرم اصلی برای نمایش و highlight؛ نرمال‌سازی index/query باید نسخه‌دار باشد.
**معیار پذیرش:** تست‌های جفت query/document برای املای معادل، false-positive و مرز واژه‌ها؛ اندازه‌گیری recall و precision.

### CAP-CRAWL: کشف، زمان‌بندی و دریافت وب
**هدف:** رشد کنترل‌شده corpus با رعایت سایت مقصد.
- seed، کشف میزبان از لینک‌های خروجی و منابع عمومی/داوطلبانه.
- canonicalization URL، حذف queryهای رهگیری، جلوگیری از URL explosion و loop.
- اولویت‌بندی host و URL، revisit متناسب با تغییر/کیفیت/تازگی و سهم منصفانه بین میزبان‌ها.
- آزمایش محدود میزبان جدید قبل از افزایش بودجه crawl.
- صف bounded، backpressure و بودجه محدود برای hostها.
- مدیریت 2xx/3xx/4xx/5xx، retry محدود، exponential backoff، احترام به Retry-After و pause میزبان‌های خراب/throttled.
- redirect محدود و اعتبارسنجی دوباره مقصد هر redirect.
- محدودیت هم‌زمانی و نرخ درخواست per-origin؛ درخواست‌های کند نباید میزبان‌های دیگر را متوقف کنند.
**معیار پذیرش:** scheduler fairness، crawl politeness، bounded memory، ادامه کار بعد از restart و عدم حلقه URL.

### CAP-ROBOTS: سیاست دسترسی
**هدف:** جلوگیری از دریافت URLهای ممنوع و پرهیز از فشار نامناسب.
- دریافت و cache کردن robots.txt؛ parse user-agent، allow/disallow و crawl-delay در حد پشتیبانی parser.
- خطای موقت دریافت robots نباید به‌اشتباه مجوز دائمی ایجاد کند.
- احترام به meta robots و X-Robots-Tag (noindex/nofollow).
- سیاست روشن برای robots unavailable، redirect، cache expiry و خطا.
**معیار پذیرش:** تست fixture برای allow/disallow، wildcard، end-anchor، user-agent، cache و failure mode.

### CAP-NET-SEC: امنیت لایه شبکه / SSRF
**هدف:** crawler فقط به HTTP(S) عمومی و مجاز دسترسی داشته باشد.
- رد scheme غیر HTTP(S)، credential در URL، portهای غیرمجاز طبق policy، loopback، private، link-local، multicast، unspecified، reserved و metadata endpointها.
- بررسی همه IPهای resolve‌شده و pin کردن resolution هنگام اتصال برای کاهش DNS rebinding.
- اعتبارسنجی مجدد در redirect؛ عدم واگذاری redirect خودکار بدون بررسی.
- timeout اتصال/کل درخواست، حد body، محدودیت header، و جلوگیری از decompression bomb.
- عدم follow کردن redirect به host/IP ممنوع؛ عدم نشت credential و header حساس بین originها.
**معیار پذیرش:** تست‌های IPv4/IPv6، mixed DNS answers، redirect-to-private، rebinding، oversized body و timeout.

### CAP-PROCESS: پردازش محتوا
**هدف:** از هر پاسخ فقط یک بار parse انجام شود و همه مشتقات لازم از همان درخت سند ساخته شوند.
- decode charsetهای متداول وب فارسی از جمله Windows-1256 و UTF-8 با fallback کنترل‌شده.
- استخراج title، description، متن اصلی، canonical، publication date، زبان و metadata ساختاری.
- حذف script/style/navigation/boilerplate با احتیاط؛ محتوای اصلی باید حفظ شود.
- استخراج لینک‌ها و anchor text، با cap تعداد/طول.
- تشخیص JSON-LD/Schema.org خبر فقط با شواهد معتبر.
- اعمال robots meta و canonical به سند.
- محدودیت طول متن، لینک‌ها و metadata.
**معیار پذیرش:** fixtureهای فارسی واقعی‌نما و adversarial؛ مقایسه precision استخراج و هزینه parse.

### CAP-MEDIA: جست‌وجوی metadata رسانه
**هدف:** کشف و بازیابی تصاویر/ویدئوهای عمومی مرتبط با صفحات.
- استخراج og:image، twitter:image، srcset و عناصر تصویری معنادار؛ حذف icon، tracker، spacer و تصویر تزئینی.
- استخراج video metadata از HTML/structured data و تشخیص stream/thumbnail/title/description/duration.
- URLهای رسانه باید absolute، HTTP(S)، عمومی و ایمن باشند.
- فایل تصاویر/ویدئوها دانلود یا cache نمی‌شوند؛ فقط metadata و reference URL ذخیره می‌شود.
- پردازش رسانه از همان HTML parse صفحه استفاده می‌کند؛ crawler و DB و صف crawler رسانه جدا ساخته نمی‌شود.
- index متن، تصویر و ویدئو می‌تواند schema/segment جدا داشته باشد، اما lifecycle و منابعش یکپارچه و قابل‌کنترل است.
**معیار پذیرش:** استخراج دقیق metadata و search pagination؛ هیچ درخواست دانلود فایل asset در pipeline مجاز نیست.

### CAP-DUP: تشخیص تکرار و شباهت
**هدف:** کاهش duplicate و جلوگیری از اشغال نتایج با نسخه‌های مشابه.
- hash دقیق محتوا برای duplicate دقیق.
- fingerprint تقریبی (مانند SimHash یا روش بهتر) برای near-duplicate.
- آستانه و روش candidate search باید با corpus مصنوعی و benchmark مقایسه شود.
- duplicate بودن نباید به‌صورت بی‌مدرک مالکیت محتوا یا انتساب کپی را نتیجه بگیرد.
**معیار پذیرش:** false positive/negative در مجموعه‌های مشابه و متفاوت؛ هزینه محاسبه و memory.

### CAP-RANK: رتبه‌بندی
**هدف:** ترکیب relevance متنی با سیگنال‌های کیفیت.
- تطبیق title/body/description و phrase/partial match.
- کیفیت صفحه، اعتبار میزبان، لینک‌های ورودی معتبر، تازگی و وضعیت دسترسی.
- تنوع میزبان و جلوگیری از link-farm / spam.
- وزن سیگنال‌ها نسخه‌دار و قابل ارزیابی باشد؛ سیگنال‌های متناقض یا داده ناکافی باید وزن محافظه‌کارانه بگیرند.
**معیار پذیرش:** ranking evaluation و ablation هر سیگنال؛ جلوگیری از افت MRR/nDCG.

### CAP-SPAM: تشخیص اسپم
**هدف:** کاهش صفحات gambling/SEO spam/link farms و محتوای کم‌کیفیت، بدون حذف خبر یا مقاله مشروع.
- سیگنال‌های URL/host/title/body/link density/duplicate و context.
- page score و site-level quality منفصل باشند.
- ارزیابی با false-positive مهم است؛ موضوع حساس به زبان و بافت است.
- امتیاز سایت به‌صورت incremental و bounded محاسبه شود، نه full corpus scan در هر چرخه.
**معیار پذیرش:** precision/recall روی مجموعه برچسب‌خورده مستقل و audit نمونه‌ها.

### CAP-GRAPH: اعتبار لینک و گراف
**هدف:** استفاده از لینک‌های معتبر برای تخمین authority بدون انتقال اعتماد از spam domains.
- مدل گراف باید وزن، freshness و اعتبار source را لحاظ کند.
- محاسبه باید incremental یا batch-bounded باشد.
- الگوریتم، تعداد iteration، damping و cache باید با benchmark انتخاب شوند.
**معیار پذیرش:** پایداری رتبه، bounded runtime، آزمایش propagation از/به سایت‌های مشکوک.

### CAP-FRESH: تازگی و تاریخ
**هدف:** boost متناسب به خبرها و صفحات زمان‌حساس.
- parse تاریخ Gregorian و Jalali و متن تاریخ فارسی.
- تشخیص title date و publication date با confidence.
- تاریخ غیرممکن یا آینده نباید bonus بگیرد.
- freshness نباید بر relevance غالب شود.
**معیار پذیرش:** fixture تاریخ‌های شمسی/میلادی، سال ناقص، عددهای فارسی و موارد مبهم.

### CAP-AVAIL: پایش دسترسی
**هدف:** سنجش دسترسی دامنه از محل استقرار crawler، نه ادعای دسترسی جهانی.
- ثبت زمان آخرین probe، DNS، TCP/TLS، HTTP و latency.
- خطاها باید class بندی شوند؛ عدم دسترسی موقت معادل حذف صفحه نیست.
- جست‌وجو باید حتی هنگام failure probe همچنان نتایج cached/indexed را ارائه کند.
**معیار پذیرش:** تست timeout/DNS/TLS/HTTP، و جداسازی health از readiness.

### CAP-API: API و رابط جست‌وجو
**هدف:** ارائه API پایدار و UI داخلی برای queryهای وب، خبر، تصویر و ویدئو.
- endpoints search/news/images/videos، health/live/ready.
- validation، pagination، محدودیت concurrency و rate limit جداگانه برای مسیرهای سنگین.
- خروجی امن؛ URLهای برگشتی باید validate شوند و HTML کاربر escape شود.
- UI باید با network قطع‌شده نیز از منابع static محلی قابل‌استفاده باشد.
**معیار پذیرش:** API contract tests، rate limit، concurrency و امنیت خروجی.

### CAP-ADMIN: مدیریت و عملیات
**هدف:** اپراتور بتواند وضعیت موتور، سلامت، منابع و خطاها را بفهمد و عملیات مجاز را ایمن اجرا کند.
- کنترل start/stop موتور، وضعیت پایدار و recovery پس از restart.
- نمایش crawl throughput، queue depth، errors، RAM/CPU/disk، index freshness و backup health.
- مدیریت امن حساب‌ها/نشست‌ها و audit تغییرات.
- عملیات privileged فقط allowlist شده؛ shell command عمومی از پنل ممنوع.
- کارهای maintenance طولانی باید bounded، resumable و قابل مشاهده باشند.
**معیار پذیرش:** auth/session tests، RBAC، audit، crash/restart و عملیات destructive guard.

### CAP-OPS: استقرار و پایداری
**هدف:** اجرای مستقل روی یک Linux VPS، قابل نصب، ارتقا، backup/restore و rollback.
- یک سرویس اصلی و یک control plane؛ سرویس‌های مجزای بی‌دلیل یا job runner بیرونی لازم نیستند.
- runtime dependencies تا حد ممکن local و بدون API خارجی.
- backup/restore فقط برای دیتابیس/ایندکس خود Paida2؛ تست restore روی داده مصنوعی.
- graceful shutdown، crash consistency، disk-full policy، logs/metrics و health endpoints.
- نصب/update/rollback idempotent و محافظه‌کارانه.

## 3) نیازهای غیرعملکردی اولویت‌دار
1. صحت و دوام داده‌های تولیدشده توسط Paida2.
2. امنیت crawler و کنترل دسترسی.
3. کیفیت بازیابی فارسی.
4. p95 جست‌وجو و freshness index.
5. محدودیت روشن RAM/CPU/I/O و کنترل backpressure.
6. قابلیت نگهداری و عملیات ساده.

## 4) قابلیت‌های خارج از محدوده نسخه اول
- شبکه تبلیغاتی، auction، billing، CPC و پنل تبلیغ‌دهنده.
- دانلود/آرشیو فایل media یا HTML کامل.
- browser rendering و اجرای JavaScript سایت‌ها.
- استفاده اجباری از Google/Bing یا APIهای بیرونی.
- سیستم توزیع‌شده چند-node قبل از اثبات نیاز.
- import/migrate از Paida یا هر منبع داده عملیاتی قدیمی.
