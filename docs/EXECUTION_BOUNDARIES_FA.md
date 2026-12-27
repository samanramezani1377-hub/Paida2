# مرزبندی GitHub Actions و VPS در Paida2

## هدف و اصل معماری

Paida2 دو محیط اجرایی با هدف، منابع و چرخه عمر متفاوت دارد. این دو محیط نباید با یک سیاست concurrency، batch، persistence یا deployment اداره شوند.

1. **GitHub Actions: کارخانه آماده‌سازی و اعتبارسنجی**؛ اجرای CI، آماده‌سازی اولیه داده‌های مهاجرت، ساخت/اعتبارسنجی Snapshot و Index قابل‌انتقال، تست کیفیت و انتشار نسخه‌های نرم‌افزار و Artifactها.
2. **VPS: محیط عملیاتی دائمی**؛ اجرای API و موتور جست‌وجو، نگهداری داده زنده، Crawl و پردازش پیوسته، ضداسپم/کیفیت، Embedding، Index و پاسخ‌گویی به جست‌وجوی کاربران.

GitHub Actions جایگزین موتور دائمی VPS نیست. بعد از تحویل موفق داده/Index و نسخه نرم‌افزار، کار روزمره محصول باید روی VPS انجام شود. VPS نباید برای ادامه کار به یک GitHub Actions job زنده یا فایل موقت Runner وابسته باشد.

## مرز مسئولیت‌ها

| حوزه | GitHub Actions | VPS |
|---|---|---|
| CI کد | format، lint، unit/integration tests، build و smoke | اجرای نسخه Release تأییدشده |
| آماده‌سازی اولیه داده مهاجرت | دریافت Artifactهای منبع، بررسی checksum/manifest، استخراج، تبدیل و import به snapshot مستقل | دریافت و نصب Snapshot تأییدشده؛ نه اجرای مجدد pipeline سنگین مهاجرت |
| ساخت Index اولیه | ساخت کامل Index از Snapshot، اعتبارسنجی شمارش اسناد و ساخت Bundle قابل‌انتقال | نصب/بازیابی Bundle و آغاز سرویس‌دهی؛ نگهداری و به‌روزرسانی بعدی Index |
| تست کیفیت / Judge | اجرای دستی و قابل‌تکرار روی Snapshot و Index مشخص | جمع‌آوری telemetry و داده‌های لازم برای ارزیابی، بدون اجرای خودکار Judge |
| Crawl دائمی | ممنوع؛ فقط fixture و تست کنترل‌شده | پیوسته، چند worker و با رعایت robots و محدودیت میزبان |
| Spam/Quality | تست مدل، regression و ارزیابی Snapshot | پردازش و به‌روزرسانی سیگنال‌ها در جریان عملیاتی |
| Embedding و Feed | ساخت سریع اولیه و کامل Index | پردازش پیوسته و incremental اسناد جدید/تغییریافته |
| Resource management | بیشینه‌سازی throughput در سقف واقعی Runner و بدون OOM/اشباع دیسک | governor تطبیقی با اولویت latency و availability جست‌وجو |
| Persistence | Artifact نسخه‌دار و قابل‌تکرار؛ فایل موقت Runner منبع پایدار نیست | PostgreSQL منبع حقیقت، Vespa projection قابل‌بازسازی، volume پایدار و backup |
| انتشار | Release باینری و Artifactهای مهاجرت/Index با checksum و provenance | نصب/ارتقا/rollback نسخه تأییدشده و حفظ داده‌های عملیاتی |

## سیاست منابع در GitHub Actions

هدف اصلی این محیط، تمام کردن سریع و قابل‌اعتماد عملیات یک‌باره و تستی است؛ بنابراین نباید محدودیت‌های محافظه‌کارانه VPS را به آن تحمیل کرد.

- Runner در این مرحله عمداً روی ubuntu-latest رایگان ثابت می‌ماند؛ Runner بزرگ‌تر یا self-hosted انتخاب نمی‌شود. به‌جای آن، CPU و RAM واقعی Runner خوانده و Batch، embedding workers و feed workers به‌صورت bounded و تطبیقی انتخاب می‌شوند.
- تعداد workerهای تبدیل، embedding و feed باید قابل تنظیم و با benchmark انتخاب شود. مقدارها باید از ظرفیت CPU/RAM/disk و سرعت PostgreSQL، TEI و Vespa محاسبه شوند؛ نه اینکه یک عدد ثابت برای همه Runnerها فرض شود.
- در نبود فشار جست‌وجوی کاربران، concurrency می‌تواند بسیار بالاتر از VPS باشد. این کار باید با queue محدود، backpressure، محدودیت حافظه، batchهای قابل‌کنترل و توقف امن در کمبود دیسک انجام شود.
- throughput، زمان هر مرحله، peak RAM، CPU، disk I/O، فضای باقی‌مانده، embedding latency، feed latency، retry و تعداد اسناد موفق/ناموفق ثبت شود.
- شکست یا لغو job نباید Artifact ناقص را به‌عنوان خروجی معتبر منتشر کند. انتشار فقط بعد از validation کامل، checksum و manifest انجام شود.
- Checkpoint ساخت Index در GitHub Actions با کلیدهای وابسته به snapshot، نسخه schema و builder در Actions cache نگهداری می‌شود. PostgreSQL data directory و Vespa state پس از shutdown تمیز ذخیره می‌شوند؛ cacheهای بزرگ‌تر از سقف ۶ GiB ذخیره نمی‌شوند و در این حالت مسیر download/restore عادی fallback است. فایل RUNNER_TEMP به‌تنهایی persistence محسوب نمی‌شود.
- CI معمولی باید سریع و مستقل بماند. Import، ساخت Snapshot، ساخت Index اولیه و Judge فقط با trigger دستی/صریح اجرا شوند؛ هیچ Push یا CI عادی نباید ناخواسته عملیات چندساعته و چندگیگابایتی را آغاز کند.
- Judge همچنان manual-only است؛ نه push، نه pull_request و نه schedule.

## سیاست منابع در VPS

هدف VPS سرویس‌دهی پایدار و دائمی است، نه حداکثر throughput یک‌باره.

- Search و API اولویت دارند. Crawl، Spam/Quality، Embedding و Index کارهای پس‌زمینه‌اند و باید در زمان فشار جست‌وجو منابع را واگذار کنند.
- یک موتور دائمی با صف‌ها و workerهای هماهنگ اجرا شود؛ jobهای زمان‌بندی‌شده و مستقل جایگزین این موتور پیوسته نشوند.
- concurrency و batch بر اساس CPU/load، حافظه قابل‌استفاده (شامل cgroup)، فضای دیسک، تعداد جست‌وجوهای فعال و سلامت downstream تنظیم شوند.
- علاوه بر منابع میزبان، latency و queue depth در PostgreSQL، TEI و Vespa، خطاها، نرخ retry و نرخ پیشرفت باید در تصمیم governor وارد شوند.
- تمام صف‌ها bounded باشند؛ backpressure از رشد بی‌نهایت RAM جلوگیری کند. per-host politeness و robots crawl-delay مستقل از تعداد workerها حفظ شوند.
- عملیات feed باید idempotent باشد. PostgreSQL منبع حقیقت بماند و تأیید indexed فقط پس از موفقیت feed/delete در Vespa انجام شود.
- Restart یا crash نباید باعث از دست رفتن job، تکرار غیرقابل‌کنترل یا نیاز به rebuild کامل شود.
- داده PostgreSQL و volumeهای Vespa باید روی storage پایدار باشند. Backup، restore، rebuild و rollback باید مستند و آزمایش‌شده باشند.
- ظرفیت نهایی VPS باید با benchmark روی سخت‌افزار مقصد تعیین شود؛ عدد حداقلی مستندات فعلی به‌تنهایی تضمین ظرفیت تولید نیست.

## وضعیت مشاهده‌شده در کد فعلی main

### GitHub Actions

- .github/workflows/ci.yml: CI کد و تست‌های خودکار.
- .github/workflows/import-judge-snapshot.yml: آماده‌سازی دستی Source handoff؛ امکان reuse کردن Artifact قبلی در صورت ثابت بودن IDهای منبع و refresh صریح.
- .github/workflows/import-judge-database.yml: تبدیل/import منبع به PostgreSQL snapshot و انتشار Artifact دیتابیس؛ trigger دستی یا زنجیره‌ای پس از موفقیت Prepare.
- .github/workflows/paida2-main-index.yml: دیتاست معتبر و جدیدترین Checkpoint/Index bundle سازگار را خودکار بر اساس Snapshot انتخاب می‌کند؛ برای ادامهٔ ایندکس نیازی به وارد کردن Import Run ID نیست.
- .github/workflows/build-main-search-index.yml: ساخت دستی Index کامل با PostgreSQL، Vespa و TEI روی ubuntu-latest و انتشار Bundle با retention برابر ۹۰ روز.
- .github/workflows/judge.yml: اجرای دستی Judge روی runner مشخص‌شده.
- .github/workflows/release.yml: ساخت و انتشار باینری Linux از tag.

Builder فعلی منابع cgroup/CPU/RAM را می‌خواند و Batch، تعداد embedding worker و feed worker را در بازه‌های ایمن تعیین می‌کند. embedding batchها با pipeline محدود اجرا می‌شوند تا Embedding batch بعدی هنگام Feed batch قبلی پیش برود. TEI در workflow ظرفیت درخواست تا ۱۲۸ ورودی دارد؛ سقف عملی Batch توسط resource profile builder تعیین می‌شود. job همچنان روی ubuntu-latest رایگان اجرا می‌شود.

### VPS

- deploy/docker-compose.yml، PostgreSQL، Vespa و TEI را با volumeهای پایدار اجرا می‌کند؛ TEI فعلاً CPU و max-client-batch-size برابر ۳۲ دارد.
- deploy/paida.service برنامه دائمی Rust را اجرا می‌کند.
- src/scheduler.rs یک ResourceGovernor دارد که CPU، load، حافظه host/cgroup، فضای دیسک و تعداد جست‌وجوهای فعال را می‌خواند و crawl concurrency و index batch را تنظیم می‌کند.
- src/engine/mod.rs، index maintenance را پیوسته اجرا می‌کند و batch آن را از governor می‌گیرد؛ crawler نیز worker pool را به‌صورت پویا با بودجه governor تنظیم می‌کند.
- بنابراین ادعای «VPS هم کاملاً از batch ثابت استفاده می‌کند» دقیق نیست: اندازه batch بیرونی Index و تعداد workerهای Crawl در کد فعلی تطبیقی‌اند.
- با این حال، در src/index/mod.rs مقدار MAX_EMBED_BATCH=32 و feed concurrency برابر ۱۶ ثابت است. این سقف‌های داخلی با بزرگ شدن batch بیرونی governor خودکار افزایش نمی‌یابند.
- governor فعلی فشار را با چند شاخص میزبان و تعداد جست‌وجوها تخمین می‌زند؛ هنوز latency/queue depth و فشار واقعی PostgreSQL، TEI و Vespa را مستقیماً وارد کنترل نمی‌کند.

## شکاف‌های مهم و کارهای لازم

### P0 — پیش از استفاده عملیاتی از داده مهاجرت و Index

1. **قرارداد تحویل GitHub به VPS:** یک قالب نسخه‌دار و واحد برای Bundle تعریف شود: snapshot ID، source artifact IDs، schema/index format version، model/version، document counts، checksums، build config و timestamp.
2. **دستور نصب/بازیابی Bundle روی VPS:** در مستندات فعلی نصب، PostgreSQL تازه و Vespa تازه بالا می‌آیند؛ مسیر عملیاتی کامل برای دریافت Bundle، اعتبارسنجی، restore دیتابیس و نصب Vespa index به‌صورت یک عملیات کنترل‌شده باید مشخص و پیاده‌سازی شود.
3. **فعال‌سازی اتمیک:** Bundle جدید ابتدا در فضای staging نصب و بررسی شود؛ فقط بعد از readiness و تطبیق شمارش اسناد، به نسخه فعال تبدیل شود. شکست باید امکان برگشت به نسخه قبلی را بدهد.
4. **رفع ابهام منبع حقیقت بعد از bootstrap:** روشن شود کدام داده‌ها از snapshot اولیه وارد PostgreSQL می‌شوند و پس از آن فقط VPS مالک تغییرات زنده است. هیچ Workflow GitHub نباید Snapshot قدیمی را ناخواسته روی داده زنده VPS overwrite کند.
5. **پایداری handoff:** Artifact دیتابیس به ۹۰ روز افزایش یافته است؛ source handoff و Index bundle نیز باید با همین چرخه بازیابی سازگار بمانند. cacheهای immutable برای dump و PostgreSQL/Index checkpoint استفاده می‌شوند، اما انقضای artifact منبع هنوز باید در زمان انتخاب run کنترل شود.

### P1 — بهینه‌سازی builder در GitHub Actions

1. انتخاب Runner بزرگ‌تر عمداً خارج از دامنه است؛ حفظ ubuntu-latest رایگان قطعی است. resource profile تطبیقی برای CPU/RAM واقعی و سقف‌های امن Batch/Worker پیاده‌سازی شده است.
2. Benchmark کردن ترکیب‌های batch، embedding concurrency و feed concurrency؛ انتخاب سریع‌ترین تنظیمی که بدون OOM، timeout و اشباع disk کار می‌کند.
3. زمان‌های embedding/feed و زمان کل page/media build در manifest ثبت می‌شوند؛ مدت Restore نیز در log workflow ثبت می‌شود. اندازه‌گیری مجزای Download، scan/query، archive و checksum هنوز نیازمند تکمیل telemetry است.
4. Cache بین Runها برای source dump، PostgreSQL data directory و Vespa state اضافه شده است؛ checkpoint فایل Index با snapshot و fingerprint سازگاری کنترل می‌شود. سقف cache برابر ۶ GiB است و برای داده بزرگ‌تر fallback به restore کامل باقی می‌ماند.
5. انتشار Artifact فقط پس از بررسی دقیق manifest، شمارش منبع و مقصد، وجود هر سه نوع سند page/image/video، checksum و قابلیت بازکردن archive.
6. نگهداری cache مدل و dependencyها در حدی که زمان دانلود تکراری کم شود؛ cache نباید صحت نسخه مدل یا داده را مبهم کند.
7. download dump و pg_restore در صورت وجود cache معتبر تکرار نمی‌شوند؛ cache از artifact name و snapshot/build fingerprint جداگانه کلید می‌گیرد. cache miss یا اندازه بزرگ‌تر از سقف، به مسیر دانلود و restore کامل برمی‌گردد.

### P1 — تکمیل governor در VPS

1. تبدیل سقف‌های ثابت MAX_EMBED_BATCH=32 و feed concurrency 16 به بودجه تطبیقی و قابل‌پیکربندی با سقف ایمن.
2. اندازه‌گیری زمان پاسخ TEI و Vespa، queue depth، connection pool و خطاها؛ کاهش خودکار بار در صورت کند شدن downstream.
3. تفکیک بودجه CPU/RAM بین API/search، crawl، embedding و feed؛ حفظ حداقل منابع رزرو‌شده برای Search.
4. کنترل هم‌زمانی و backpressure بین مراحل Crawl → extraction/quality/spam → embedding → feed؛ هیچ مرحله‌ای نباید با تولید بیش از ظرفیت مرحله بعد، حافظه را پر کند.
5. ثبت نمودار و log برای بودجه تصمیم‌گیری‌شده، علت کاهش/افزایش workerها، throughput و latency.
6. تست governor روی VPS با بار جست‌وجوی هم‌زمان، کمبود RAM/disk، کندی TEI/Vespa و restart.

### P1 — چرخه عمر و عملیات VPS

1. نصب یا update برنامه نباید داده زنده و volumeهای PostgreSQL/Vespa را حذف کند.
2. Backup باید از PostgreSQL و اطلاعات لازم برای بازیابی Index/پیکربندی نسخه‌دار باشد؛ Restore عملی در سرور جداگانه تست شود.
3. اگر Vespa خالی یا خراب شد، replay از outbox باید قابل اتکا و بدون import مجدد Snapshot قدیمی باشد.
4. deploy نسخه جدید باید health check، smoke query، rollback باینری و سیاست سازگاری schema داشته باشد.
5. مانیتورینگ دیسک، رشد PostgreSQL/Vespa، حجم outbox، نرخ crawl/index، خطاها و مدت زمان backlog لازم است.

### P2 — کیفیت و صحت

1. ضداسپم و ranking باید از داده تولیدشده تا پاسخ API به‌صورت end-to-end سنجیده شوند؛ ذخیره فیلد به‌تنهایی اثبات استفاده از سیگنال نیست.
2. duplicate/near-duplicate، freshness، authority و graph signals با تست integration و ablation ارزیابی شوند.
3. برای فارسی، مجموعه query/document برچسب‌خورده و معیارهای nDCG@10، MRR و Recall@10 نگهداری شود.
4. تست خرابی بین feed موفق و acknowledgement دیتابیس، crash/restart، تکرار پیام، update/delete و recovery انجام شود.

## معیار پذیرش نهایی

### GitHub Actions
- عملیات سنگین فقط با trigger دستی/صریح آغاز شود.
- سریع‌ترین تنظیم پایدار روی Runner انتخاب‌شده با benchmark قابل‌تکرار اثبات شود.
- هیچ Artifact ناقص یا بدون checksum منتشر نشود.
- اجرای مجدد از روی خروجی immutable مراحل موفق را بی‌دلیل تکرار نکند.
- Bundle در یک VPS خالی قابل نصب و اعتبارسنجی باشد.

### VPS
- موتور بعد از reboot به‌صورت خودکار بالا بیاید و صف‌ها را از PostgreSQL ادامه دهد.
- جست‌وجو در زمان فشار Crawl/Index اولویت و latency قابل‌قبول داشته باشد.
- workerها و batchها با منابع و فشار واقعی downstream تطبیق پیدا کنند.
- restart یا قطع هر سرویس باعث از دست رفتن داده و نیاز به مهاجرت مجدد نشود.
- backup/restore، index rebuild و rollback با آزمون عملی تأیید شوند.

## ترتیب اجرای پیشنهادی

1. ابتدا قرارداد Bundle و نصب/فعال‌سازی آن روی VPS را کامل کنیم؛ این اتصال حیاتی بین دو محیط است.
2. سپس builder GitHub را با Runner profile، benchmark و checkpoint/reuse سریع و قابل‌بازیابی کنیم.
3. بعد governor VPS را با شاخص‌های downstream و کنترل batch/embedding/feed تکمیل کنیم.
4. سپس چرخه recovery، backup/restore و deploy/rollback را با fault-injection و تست عملی VPS تأیید کنیم.
5. در پایان quality/ranking و soak/load test را روی محیط VPS اعتبارسنجی کنیم.

این سند مرز مسئولیت‌ها را تعیین می‌کند؛ جزئیات اجرایی هر مورد باید در Issue مستقل با معیار پذیرش و شواهد تست پیگیری شود.
