# راهنمای snapshot و workflow «قاضی»

## وضعیت منبع
مخزن `samanramezani1377-hub/Paida` فقط‌خواندنی باقی می‌ماند. Workflow مقصد فقط Artifactهای آن را می‌خواند و هیچ commit، فایل، branch یا دیتابیسی در Paida تغییر نمی‌دهد.

در اجرای Import، آخرین Artifact موفق و منقضی‌نشده از هر دسته در همان لحظه انتخاب می‌شود:
- آخرین `paida-data` از workflowهای موفق `Crawl`، `Measure` یا `Spam Scan`.
- آخرین `spam-audit-report` موفق از `Spam Scan`.
- بالاترین نسخهٔ `paida-images-vNNNNNN` از workflow موفق `Media Crawler`.

در بررسی ۲۶ دسامبر ۲۰۲۶، Artifact اصلی `paida-data` با شناسهٔ `17914726430` از Spam Scan موفق و Artifact گزارش Spam با شناسهٔ `17914392428` در همان run وجود داشت. Artifact رسانه `paida-images-v000002` با شناسهٔ `17827609074` بود. Workflow هنگام اجرا دوباره فهرست را می‌خواند و این IDها را hard-code نکرده است.

## داده‌های منتقل‌شده
اطلاعات Crawl شامل صفحات و متن zstd اصلی، hostها، وضعیت صف/بازبینی، لینک‌های بین سایت‌ها، anchorها، robots، sitemap، redirect، امتیازها و سیگنال‌های Spam/Quality، SimHash، tombstoneهای ایندکس و checkpoint طبقه‌بندی خبر است.

Media Crawler در دیتاست مستقل خود شامل همهٔ صفحه‌های خزیده‌شده، همهٔ image metadata و video metadata، وضعیت producer، import history، تغییرهای معوق و manifest تغییر نسخه‌دار منتقل می‌شود. Artifact رسانه‌ای بررسی‌شده دارای ۴۰۲٬۵۲۰ تصویر، ۲٬۱۳۲ ویدئو و ۲۶۸٬۴۲۵ صفحهٔ مرجع بود؛ manifest نسخهٔ ۲ نیز ۲۹۳٬۷۶۷ تغییر تصویر و ۱٬۳۳۲ تغییر ویدئو داشت. checksum manifest پیش از ورود بررسی می‌شود.

Spam Audit شامل summary JSON، گزارش Markdown و همهٔ ردیف‌های page/site review است. آخرین audit بررسی‌شده ۱٬۹۸۱٬۶۷۹ صفحهٔ امتیازدهی‌شده و صفر صفحهٔ pending گزارش کرد.

فایل‌های واقعی عکس و ویدئو دانلود نمی‌شوند؛ فقط metadata و URLهای آن‌ها منتقل می‌شوند. حساب‌های مدیریتی، sessionها و داده‌های احراز هویت Paida منتقل نمی‌شوند؛ آن‌ها بخشی از corpus ارزیابی جست‌وجو نیستند.

## جداسازی و read-only
تمام دادهٔ قدیمی در schema مجزای `judge_snapshot` در PostgreSQL نگهداری می‌شود؛ جداول زندهٔ crawler Paida2 دست‌نخورده می‌مانند. متن فشردهٔ صفحات به صورت `BYTEA` حفظ می‌شود. هیچ داده‌ای به جدول‌های اصلی برنامهٔ Paida2 کپی نمی‌شود.

Workflow نقش `paida_snapshot_reader` را بدون مجوز نوشتن ایجاد می‌کند و برای هر اجرا یک login موقت `paida_judge_reader` می‌سازد. `default_transaction_read_only=on` و ممنوع‌بودن UPDATE در runtime آزمون می‌شود. جست‌وجو فقط SELECT انجام می‌دهد.

## Index و ابزار ارزیابی
Vespa روی snapshot صفحات، تصاویر و ویدئوها ایندکس می‌سازد. برای صفحات، BM25 روی عنوان/توضیح/متن کامل و HNSW روی embedding چندزبانه E5-small استفاده می‌شود. برای embedding صفحه، passage ابتدایی کوتاه به‌کار می‌رود تا ساخت index برای corpus بزرگ قابل اجرا بماند؛ BM25 همچنان متن کامل ذخیره‌شده را می‌بیند.

ساخت ایندکس checkpoint دارد. پس از هر batch موفق، cursor آخرین URL یا کلید رسانه ذخیره می‌شود؛ اجرای مجدد روی همان Runner و همان snapshot از همان نقطه ادامه می‌دهد. فایل dump PostgreSQL، پوشهٔ state مربوط به Vespa و index checkpoint در مسیر snapshot دائمی Runner قرار می‌گیرند.

فایل `queries/judge.tsv` فقط دسته و متن ۴۷۱ پرسش را نگه می‌دارد. ستون‌های دامنهٔ موردانتظار از فایل قبلی حذف شده‌اند. هیچ URL-match یا معیار Hit@10 در workflow جدید وجود ندارد. قاضی پنج نتیجهٔ اول Vespa را می‌گیرد و CrossEncoder چندزبانه `BAAI/bge-reranker-v2-m3` محتوای title و excerpt را نسبت به query امتیاز می‌دهد. گزارش relevance در top‑5، MRR@5، سهم نتایج relevant در top‑5، freshness و دامنه‌های مشکوک را می‌سازد. امتیاز CrossEncoder قضاوت مدل است، نه حقیقت انسانی؛ نتایج ضعیف نیازمند بازبینی انسانی هستند.

## الزامات پیش از اجرای Import
دو تنظیم GitHub لازم است که از داخل ابزار GitHub قابل ایجاد یا ثبت نیستند و باید در تنظیمات repository انجام شوند:

1. در `Paida2 > Settings > Secrets and variables > Actions` یک Repository Secret به نام `PAIDA_SOURCE_READ_TOKEN` بساز. مقدار آن یک fine-grained Personal Access Token فقط‌خواندنی است که فقط به repository `Paida` دسترسی دارد و مجوز `Actions: Read-only` دارد. این توکن صرفاً برای فهرست و دانلود Artifactهای repo منبع استفاده می‌شود؛ `GITHUB_TOKEN` مخزن Paida2 به‌تنهایی مجوز خواندن Artifactهای repo دیگر را ندارد.
2. یک Linux x64 self-hosted runner به Paida2 متصل کن و label اختصاصی `paida-large-disk` به آن بده. روی همان ماشین Docker، zstd و حداقل ۶۴ GiB RAM و ۱۵۰ GiB SSD آزاد لازم است. مسیر پیش‌فرض نگهداری نسخه‌ها `/srv/paida2/main-search-indexes` است؛ این پوشه باید پیش از ثبت Runner ساخته و برای کاربر runner قابل نوشتن باشد. چون مسیر باید بین اجراها باقی بماند، Runner نباید ephemeral باشد.

نمونه آماده‌سازی مسیر روی ماشین Runner:

```bash
sudo mkdir -p /srv/paida2/main-search-indexes
sudo chown -R <runner-user>:<runner-user> /srv/paida2
```

به‌جای label پیش‌فرض، می‌توان در اجرای workflow مقدار label واقعی Runner خود را وارد کرد. Runner باید حداقل ۴۸ GiB RAM آزاد هنگام شروع Import داشته باشد. روی Runner استاندارد GitHub-hosted، فضای SSD به‌طور معمول فقط ۱۴ GiB است و برای این corpus کافی نیست.

## اجرای دستی
1. از Actions، workflow **Import main search-index bundle** را باز کن؛ label و مسیر snapshot را بررسی کن و Run workflow را بزن.
2. اگر کار ایندکس‌سازی قبل از پایان timeout متوقف شود، همان workflow را دوباره اجرا کن؛ روی همان Runner و همان snapshot ID، DB dump و Vespa checkpoint حفظ شده‌اند و مرحلهٔ indexing ادامه پیدا می‌کند.
3. بعد از ساخت Artifact `paida2-main-search-index-<snapshot-id>`، workflow **Judge** را هر زمان لازم داشتی به‌صورت دستی اجرا کن. می‌توانی snapshot ID خالی بگذاری تا نسخهٔ current انتخاب شود، یا ID نسخهٔ مشخصی را وارد کنی.

Import و Build Main Search Index و Judge فقط `workflow_dispatch` دارند؛ با push، pull request، Crawl، Measure یا Spam Scan خودکار اجرا نمی‌شوند.

## نگهداری نسخه
نسخهٔ کامل روی مسیر دائمی `snapshot_store/<snapshot-id>/` باقی می‌ماند و شامل PostgreSQL custom dump، آرشیو Vespa، index manifest، provenance و checksum است. برای دسترسی جایگزین، همین فایل‌ها با Artifact retention برابر ۹۰ روز در Paida2 ذخیره می‌شوند. اگر Runner عوض یا دیسک آن پاک شود، تا زمان انقضای Artifact می‌توان نسخه را از GitHub Actions بازیابی کرد؛ برای نگهداری بلندمدت مستقل از Artifact، مسیر snapshot باید روی دیسک پشتیبان‌گیری‌شده یا volume پایدار باقی بماند.

## نکتهٔ آخر
این snapshot ارزیابی به جدول‌های زندهٔ Paida2 وصل نیست. تغییرات Crawl آیندهٔ Paida2 آن را تغییر نمی‌دهد؛ برای ارزیابی corpus جدید، Import دستی را دوباره اجرا کن تا snapshot ID جدید ساخته شود.
