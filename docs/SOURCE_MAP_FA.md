# نقشه انتقال از Paida

مبنا: کامیت `ef6c6fc` از `samanramezani1377-hub/Paida` (شاخه `main`).

## کد

| منبع در Paida | مقصد در Paida2 | کار |
| --- | --- | --- |
| `normalize.rs`، `lang.rs` | `process` | انتقال. تغییر رفتار نرمال‌ساز یعنی reindex کامل |
| `extract.rs` | `process` | انتقال. تصویر و ویدیو هم از همین یک parse دربیاید |
| `spam.rs`، `simhash.rs`، `graph.rs` | `rank` و `process` | انتقال فرمول‌ها. امتیاز سایت تدریجی شود |
| `fresh.rs` | `rank` | انتقال |
| `fetch.rs` | `crawl` | انتقال با حفظ محافظت SSRF و محدودیت‌ها |
| `crawl.rs`، `priority.rs`، `sitemap.rs` | `crawl` و `engine` | تفکیک زمان‌بند از دانلود. بدون SQL مستقیم |
| `store.rs` | `storage` | بازنویسی: ماژول‌های کوچک، اسکیمای تمیز، یک نویسنده |
| `index.rs`، `media_index.rs` | `index` | یکی‌سازی مسیر ایندکس. readerها باز بمانند |
| `images.rs` | `process` و `storage` | فقط منطق استخراج. کرالر و صف جدا حذف شود |
| `api.rs`، `search.html` | `api` | انتقال با حفظ رفتار و ظاهر |
| `admin.rs`، `admin.html` | `admin` | بازنویسی و تفکیک. یک دکمه برای موتور |
| `eval.rs`، `bench.rs`، `queries/` | همان نقش | انتقال برای سنجش مبنا |
| `check.rs` | `crawl` | بررسی دسترسی داخل موتور یا بعداً |
| `seeds/`، `tests/` | همان نقش | انتقال و به‌روزرسانی |

## استقرار

| منبع در Paida | کار |
| --- | --- |
| `install.sh`، `paida-update`، `paida.service` | انتقال و ساده‌سازی |
| `paida-data`، `paida-transfer` | منطق بررسی و انتقال امن در `backup`، `restore` و `migrate` |
| `paida-job`، `paida-images-crawl.service`، sudoهای اجرای job | منتقل نشود |
| `paida-sync`، `paida_delta_*.py` و تست‌هایشان | منتقل نشود |

## داده‌ای که باید مهاجرت کند

- `paida.db` از آخرین `paida-data`
- `images.db` از آخرین `paida-images-v*` (اول تجمعی بودنش بررسی شود)
- `admin.db` سرور، اگر وجود دارد
- ایندکس‌ها منتقل نمی‌شوند و از دیتابیس بازسازی می‌شوند
