# نصب و عملیات Paida2

## استقلال runtime از سرویس‌های خارجی

الزام پروژه این است که قابلیت‌های داخلی موتور پس از استقرار روی VPS به API یا SaaS خارجی وابسته نباشند؛ از جمله Search، Embedding، spam، ranking، PageRank و evaluation. Crawl می‌تواند مستقیماً به وب‌سایت‌های عمومی متصل شود؛ قطع اینترنت فقط دریافت صفحات جدید را متوقف می‌کند و نباید Search روی داده‌های موجود را مختل کند. جزئیات و آزمون پذیرش در `docs/NETWORK_OUTAGE_RESILIENCE_FA.md` آمده است.

در پیکربندی فعلی، مدل TEI با شناسه Hugging Face معرفی شده و باید قبل از بهره‌برداری روی دیسک VPS موجود و از مسیر محلی بارگذاری شود. Docker imageها نیز باید پیش از restart روی میزبان موجود باشند. GitHub برای نصب و دریافت update فعلی استفاده می‌شود؛ به تعویق افتادن update هنگام قطعی قابل قبول است. استقلال runtime تا آزمایش عملی روی VPS تأییدشده نیست.
## معماری سرویس‌ها
Paida2 از سه سرویس زیرساختی مستقل و یک برنامه Rust تشکیل شده است:
- PostgreSQL 19 برای داده مرجع و صف خزنده
- Vespa برای BM25، بردارها و hybrid ranking
- Hugging Face TEI با مدل intfloat/multilingual-e5-small برای embeddingهای ۳۸۴بعدی
- برنامه Paida2 که با systemd اجرا می‌شود

این ترکیب از SQLite/Tantivy سنگین‌تر است. برای شروع عملی، حداقل حدود ۸ GiB RAM و ترجیحاً ۱۲ GiB یا بیشتر در نظر بگیر؛ ظرفیت واقعی باید با تعداد سند و نرخ embedding اندازه‌گیری شود.

## پیش‌نیازهای نصب
- Linux x86_64
- Docker Engine و Docker Compose v2.20 یا جدیدتر
- Vespa CLI نصب‌شده و در PATH
- curl, sha256sum, openssl, pg_dump, pg_restore, psql و systemd
- checkout مخزن Paida2

## نصب
روش فعلی نصب به GitHub Releases و رجیستری Docker دسترسی می‌خواهد و برای محیط قطع اینترنت مناسب نیست. در محیط آفلاین، تا زمان پیاده‌سازی installer مبتنی بر bundle محلی، نصب را در محیط متصل آماده و سپس همه باینری‌ها، imageها و مدل را به سرور منتقل کن؛ صرف clone کردن مخزن کافی نیست.

پس از clone کردن مخزن (روش فعلی آنلاین):
    cd Paida2
    sudo bash scripts/install.sh

Installer باینری را از آخرین GitHub Release دریافت و SHA-256 آن را بررسی می‌کند. سپس فایل‌های زیرساخت را در /opt/paida2 قرار می‌دهد، رمز تصادفی PostgreSQL می‌سازد و آن را فقط در /etc/paida/infra.env با مجوز محدود ذخیره می‌کند. URL اتصال برنامه در /etc/paida/paida.env از همان رمز ساخته می‌شود.

سپس Docker Compose را بالا می‌آورد، health سرویس‌ها را بررسی می‌کند، schema برنامه Vespa را deploy می‌کند و سرویس Paida2 را فعال می‌کند. installer به انتشار یک Release واقعی نیاز دارد؛ تا پیش از سبز شدن CI نباید Release ساخته شود.

## تنظیمات
فایل‌های زیر محرمانه‌اند و نباید commit شوند:
- /etc/paida/infra.env: رمز PostgreSQL برای Docker Compose، mode 0600
- /etc/paida/paida.env: تنظیمات برنامه و URL اتصال DB، mode 0640 و گروه paida

تنظیمات اصلی:
- PAIDA_DATABASE_URL
- PAIDA_VESPA_URL (پیش‌فرض loopback:8080)
- PAIDA_EMBEDDING_URL (پیش‌فرض loopback:8081)
- PAIDA_LISTEN (پیش‌فرض 127.0.0.1:8082)

هیچ‌یک از endpointهای PostgreSQL، Vespa یا TEI را مستقیم در اینترنت publish نکن. فقط API برنامه را از reverse proxy دارای TLS در دسترس قرار بده.

## راه‌اندازی و بررسی
    sudo systemctl status paida
    sudo systemctl status paida-infra
    sudo journalctl -u paida -f
    sudo docker compose --env-file /etc/paida/infra.env -f /opt/paida2/deploy/docker-compose.yml ps
    sudo -u paida /usr/local/bin/paida check

Readiness در مسیر /ready سلامت PostgreSQL، Vespa و embedding service را بررسی می‌کند. Health سادهٔ /health فقط زنده‌بودن فرایند API را گزارش می‌کند.

## اولین توکن مدیر
    sudo -u paida /usr/local/bin/paida admin-init

توکن یک‌بار نمایش داده می‌شود و فقط hash آن نگهداری می‌شود.

## CLI
    paida seed --url https://example.org/
    paida check
    paida backup --output /var/lib/paida/data/backup/manual.dump
    PAIDA_RESTORE_DATABASE_URL=postgresql://... paida restore --source /path/to/paida2.dump
    paida eval
    paida bench --rows 5000

Restore فقط برای dumpهای خود Paida2 است و به یک دیتابیس PostgreSQL از قبل ساخته‌شده و خالی نیاز دارد. قبل از restore نام DB مقصد را بررسی کن؛ دستور عمداً از overwrite دیتابیس دارای table جلوگیری می‌کند. هیچ import یا migration از مخزن Paida وجود ندارد.

## Backup و به‌روزرسانی
    sudo -u paida /usr/local/bin/paida backup --output /var/lib/paida/data/backup/manual.dump
    sudo bash scripts/update.sh
    sudo bash scripts/rollback.sh

Backup از نوع PostgreSQL custom format است و با pg_restore --list اعتبارسنجی می‌شود. update پیش از جایگزینی باینری، dump مستقل ایجاد می‌کند. rollback فقط باینری را برمی‌گرداند و schema دیتابیس را خودکار rollback نمی‌کند.

## سرویس‌ها
- paida-infra.service سرویس‌های Docker را بالا نگه می‌دارد.
- paida.service خود موتور Paida2 را اجرا می‌کند.
- با توقف سرویس app، containerهای PostgreSQL/Vespa/TEI حذف نمی‌شوند و داده‌های volume باقی می‌مانند.

## وضعیت اثبات
CI، benchmark واقعی، query quality، تست بازیابی عملی، soak test ۷۲ ساعته و بررسی منابع VPS مقصد باید قبل از اعلام آمادگی تولید تکمیل شوند.
