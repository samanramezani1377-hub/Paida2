# Paida2

بازنویسی مستقل و از صفر موتور جست‌وجوی Paida با تمرکز بر کیفیت نتایج، سرعت، مصرف منابع، امنیت و قابلیت نگهداری.

> **Paida2 پروژه مهاجرت نیست. هیچ دیتابیس، رکورد، فایل داده، index، backup یا Artifactای از مخزن Paida به این مخزن منتقل نمی‌شود.** مخزن قدیمی فقط مرجع read-only برای شناخت قابلیت‌ها و هدف‌های محصول است.

## اصول پروژه

- پیاده‌سازی کد از صفر؛ بدون کپی مکانیکی ساختار قدیمی
- انتخاب آزاد دیتابیس، موتور ایندکس، زبان و کتابخانه‌ها بر اساس benchmark و نیاز واقعی
- حفظ هدف و رفتار مفید قابلیت‌ها، نه الزاماً الگوریتم یا فناوری قبلی
- تست و benchmark با داده مصنوعی یا مستقل و مجاز
- استقلال کامل از دیتابیس و زیرساخت عملیاتی Paida

## اسناد

- [سیاست قطعی بازنویسی مستقل](docs/INDEPENDENT_REBUILD_POLICY_FA.md)
- [برنامه بازنویسی](docs/PLAN_FA.md)
- [نقشه مطالعاتی قابلیت‌های Paida؛ بدون انتقال](docs/SOURCE_MAP_FA.md)
- [دستورالعمل عامل‌ها](AGENTS.md)
- [راهنمای نصب و عملیات](docs/DEPLOYMENT_OPERATIONS_FA.md)
- [پروتکل benchmark و انتخاب فناوری](docs/BENCHMARK_PROTOCOL_FA.md)
- [فهرست قابلیت‌ها](docs/CAPABILITY_CATALOG_FA.md)
- [ماتریس پذیرش](docs/ACCEPTANCE_MATRIX_FA.md)
- [ارزیابی فناوری](docs/TECHNOLOGY_EVALUATION_FA.md)

## وضعیت

فعلاً مستندات پروژه به‌روزرسانی شده‌اند؛ پیاده‌سازی کد و ارزیابی فناوری باید در فازهای بعدی انجام شود.


## نصب و انتشار

پس از آماده‌شدن Release، نصب Linux x86_64 از checkout مخزن با `sudo bash scripts/install.sh` انجام می‌شود. راهنمای کامل در [Deployment Operations](docs/DEPLOYMENT_OPERATIONS_FA.md) است. انتشار فقط با tag نسخه و پس از موفقیت lint/test/build در workflow مربوط انجام می‌شود.
