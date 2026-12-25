# نصب و عملیات Paida2

## وضعیت پشتیبانی از سیستم‌عامل

بستهٔ انتشار فعلی برای Linux x86_64 تعریف شده است. بستهٔ ARM64 هنوز ساخته نمی‌شود و installer عمداً روی معماری ناشناخته متوقف می‌شود.

## نصب از Release

پس از انتشار یک tag نسخه و سبز شدن workflow انتشار:

```bash
git clone https://github.com/samanramezani1377-hub/Paida2.git
cd Paida2
sudo bash scripts/install.sh
```

installer:
- کاربر سیستمی `paida` می‌سازد.
- فایل اجرایی را از آخرین GitHub Release دریافت می‌کند.
- SHA-256 باینری را پیش از نصب بررسی می‌کند.
- سرویس systemd واحد را نصب و فعال می‌کند.
- دیتابیس خالی Paida2 را در مسیر داده خودش ایجاد می‌کند؛ هیچ منبع خارجی برای داده تنظیم نمی‌شود.

فایل تنظیمات در `/etc/paida/paida.env` است. پیش‌فرض listener برابر `127.0.0.1:8080` است و باید پشت reverse proxy دارای TLS قرار گیرد؛ پورت را مستقیم در اینترنت منتشر نکنید.

## اولین راه‌اندازی

```bash
sudo -u paida /usr/local/bin/paida admin-init
```

توکن فقط یک‌بار در خروجی نمایش داده می‌شود. آن را در password manager امن نگه دارید. پنل در `/admin` و کنترل موتور با Bearer token انجام می‌شود. موتور crawl پس از شروع سرویس در حالت متوقف می‌ماند تا اپراتور از پنل آن را آغاز کند.

## عملیات CLI

```bash
paida serve
paida seed --url https://example.org/
paida admin-init
paida check
paida backup --output /var/lib/paida/data/backup/manual.db
paida restore --source /path/to/paida2-backup.db --data-dir /var/lib/paida/restore-test
paida eval
paida bench --rows 5000
```

`restore` فقط به یک دایرکتوری دادهٔ جدید و خالی بازیابی می‌کند؛ فایل موجود را overwrite نمی‌کند. این backup و restore فقط برای دیتابیس تولیدشده توسط Paida2 هستند.

## به‌روزرسانی و rollback

```bash
sudo bash scripts/update.sh
sudo bash scripts/rollback.sh
```

Update قبل از تغییر باینری، executable قبلی و یک backup بررسی‌شده از دیتابیس Paida2 را نگه می‌دارد. Rollback فقط executable را برمی‌گرداند و دیتابیس را تغییر نمی‌دهد. اگر نسخهٔ جدید schema را جلو برده باشد، نسخهٔ قبلی ممکن است با schema جدید سازگار نباشد؛ در آن حالت بدون بررسی backup و سازگاری schema سرویس را به نسخهٔ قدیمی برنگردانید.

## Backup

موتور روزانه یک backup از DB خودش زیر `$PAIDA_DATA_DIR/backup` می‌سازد، `integrity_check` می‌گیرد و سپس فایل نهایی را اتمیک منتشر می‌کند. پس از موفقیت، فقط ۷ backup آخر نگه داشته می‌شود. شکست backup نباید backup سالم قبلی را حذف کند.

قبل از به‌روزرسانی مهم، backup دستی جداگانه هم توصیه می‌شود.

## سرویس و گزارش‌ها

```bash
sudo systemctl status paida
sudo journalctl -u paida -f
sudo systemctl restart paida
```

## محدودیت‌های فعلی

- Release workflow فقط Linux x86_64 را package می‌کند.
- نصب و update به وجود یک GitHub Release منتشرشده نیاز دارد؛ هنوز انتشار واقعی انجام نشده است.
- TLS termination، reverse proxy، DNS و firewall باید در محیط مقصد تنظیم شوند.
- تست پایداری ۷۲ ساعته، benchmark روی VPS مقصد و تست بازیابی عملیاتی هنوز باید انجام شوند.
- این سند هیچ مرحله‌ای برای import یا مهاجرت داده از مخزن Paida ندارد؛ اجرای Paida2 از دیتابیس خالی آغاز می‌شود.
