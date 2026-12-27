# بستهٔ کامل ایندکس اصلی Paida2

## هدف

Workflow دستی `Build Main Search Index` پس از تکمیل ایندکس، یک Artifact تغییرناپذیر و نسخه‌دار با نام زیر منتشر می‌کند:

`paida2-main-search-index-<snapshot-id>`

این بسته برای انتقال و بازیابی دیتاست و ایندکس ساخته شده است؛ اجرای مجدد نباید مجبور به Import مجدد داده یا تولید دوبارهٔ embeddingهای اسناد شود.

## محتویات الزامی

- `source-dataset.dump`: PostgreSQL custom dump از همان snapshot واردشده.
- `vespa-index.tar.zst`: کل دایرکتوری دادهٔ Vespa شامل اسناد Feedشده و بردارهای embedding.
- `vespa-application.zip`: دقیقاً همان Schema و application package استفاده‌شده برای ساخت ایندکس.
- `index-manifest.json`: Snapshot، fingerprint، تعداد اسناد، مدل embedding، تنظیمات رتبه‌بندی و آمار اجرا.
- `index-state.json`: آخرین checkpoint و cursor صفحات، تصاویر و ویدئوها.
- `pagerank.json`: projection کامل PageRank با Snapshot ID.
- `snapshot-id.txt` و `bundle-metadata.json`: هویت منبع و provenance اجرای ساخت.
- `BUNDLE_README.md`: راهنمای بررسی و بازیابی.
- `SHA256SUMS`: checksum تمام فایل‌های بسته به‌جز خود فایل checksum.

## کنترل‌های انتشار

قبل از انتشار، Workflow باید:
1. شناسهٔ Snapshot فایل ورودی را با Snapshot دیتابیس بازیابی‌شده تطبیق دهد.
2. dump را با `pg_restore --list`، آرشیو Vespa را با `tar --zstd -tf` و application ZIP را با `unzip -t` بررسی کند.
3. شناسهٔ Snapshot را در manifest، checkpoint، PageRank و metadata یکسان ببیند.
4. تعداد دقیق اسناد Vespa را با Feed تأییدشدهٔ صفحات و مجموع تصاویر/ویدئوها برابر کند.
5. cursor و checkpoint هر نوع سند را بررسی کند.
6. checksum همهٔ فایل‌ها را بسازد و کنترل کند.
7. پس از Upload، Artifact را دوباره دانلود و همین کنترل‌ها را مستقل تکرار کند.

اگر هر کنترل شکست بخورد، انتشار موفق اعلام نمی‌شود.

## اجرای نخست و ادامهٔ اجرا

در اجرای ناموفق قبلی `52042251679`، مرحلهٔ ساخت Vespa اصلاً شروع نشده بود؛ Cache و Artifact checkpoint نیز وجود نداشت. خطای توقف در PageRank با حذف الگوهای درصدی ناسازگار با placeholderهای Psycopg اصلاح شده است.

بنابراین نخستین اجرای واقعی باید در صفحهٔ Run workflow:
- ورودی `database_run_id` را روی `51974442698` قرار دهد تا همان handoff دیتابیس قبلی انتخاب شود.
- گزینهٔ `allow_initial_build` را فقط برای این اجرای اولیه فعال کند.

از اجرای بعدی به بعد، این گزینه باید خاموش بماند. Workflow در نبود Checkpoint معتبر، بدون اجازهٔ صریح متوقف می‌شود؛ اگر Checkpoint ناقص یا متعلق به Snapshot/fingerprint دیگری باشد نیز از ترکیب داده‌ها جلوگیری می‌کند.

## محدودیت‌های بسته

Artifact شامل وزن‌های مدل inference یعنی `intfloat/multilingual-e5-small` نیست؛ وزن‌های مدل در زمان اجرای سرویس embedding تأمین می‌شوند. اما embeddingهای خود اسناد داخل دادهٔ Vespa ذخیره شده‌اند و برای استفادهٔ عادی از ایندکس نیازی به تولید مجدد آن‌ها نیست. برای ساخت embedding پرس‌وجو در زمان جست‌وجو همچنان سرویس inference سازگار لازم است.

Artifact GitHub با retention برابر ۹۰ روز نگهداری می‌شود. برای نگهداری بلندمدت باید نسخهٔ دانلودشده در storage پایدار و پشتیبان‌گیری‌شده نگهداری شود.
