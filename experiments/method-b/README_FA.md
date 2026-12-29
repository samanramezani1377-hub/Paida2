# Method B — آموزش مستقل

این آزمایش Direct Answer، \`src/answer.rs\`، Vespa و PostgreSQL عملیاتی را تغییر نمی‌دهد.

## اجرای استاندارد با داده‌های واقعی فارسی

Workflow به‌صورت پیش‌فرض دو دیتاست رسمی را از منابع اصلی دریافت و ترکیب می‌کند:
- **MIRACL-fa**: پرسش‌ها، positive passages و negative passages که هر دو توسط داوران بومی برچسب‌گذاری شده‌اند. train به train نگاشت می‌شود و dev به‌صورت قطعی (بر اساس hash شناسهٔ پرسش) نصف‌نصف بین validation و test تقسیم می‌شود.
- **PQuAD**: فایل‌های رسمی Train، Validation و Test با splitهای اصلی. پاسخ‌های قابل‌تطبیق با متن passage مثبت‌اند و فقط پرسش‌هایی که \`is_impossible=true\` دارند منفی محسوب می‌شوند.

هیچ داوری انسانی یا برچسب‌سازی heuristic در مسیر آموزش لازم نیست. اسناد بدون قضاوت MIRACL و رکوردهای ناقص PQuAD به‌عنوان منفی فرض نمی‌شوند. هر رکورد منشأ و مجوز خودش را در metadata نگه می‌دارد؛ MIRACL با Apache-2.0 و PQuAD با CC-BY-SA-4.0 استفاده می‌شود.

برای اجرای محلی:
\`\`\`bash
python -m pip install -r experiments/method-b/requirements.txt
python experiments/method-b/prepare_public_data.py --output-dir /tmp/paida2-method-b-data
python experiments/method-b/train_eval.py --dataset /tmp/paida2-method-b-data/public-combined.jsonl --embedding-url http://127.0.0.1:8081
\`\`\`

خروجی شامل \`public-combined.jsonl\` و \`dataset-manifest.json\` است. داده‌ها در Git commit نمی‌شوند. manifest تعداد پرسش‌ها/زوج‌ها، منبع، نسخه و hash دیتاست ترکیبی را ثبت می‌کند. PQuAD test فقط برای ارزیابی نهایی است و در آموزش یا تنظیم threshold استفاده نمی‌شود.

## برچسب و split

- \`label=1\`: passage مثبت رسمی در MIRACL یا پاسخ قابل‌تطبیق PQuAD.
- \`label=0\`: passage منفی صریح MIRACL یا پرسش unanswerable با \`is_impossible=true\` در PQuAD.
- \`label=null\`: بدون judgment؛ وارد آموزش و معیارهای pairwise نمی‌شود.
- PQuAD train/validation/test به splitهای هم‌نام نگاشت می‌شوند. MIRACL train به train می‌رود و dev آن بین validation و test نصف می‌شود.
- معیارهای رتبه‌بندی تجمیعی PQuAD را شامل نمی‌شوند، چون برای هر پرسش فقط یک passage دارد.
- برای custom dataset، هر query باید split صریح داشته باشد و هر سه split باید نمونه مثبت و منفی داشته باشند.

## ارزیابی بدون آموزش مجدد

در اجرای دستی Workflow، گزینهٔ `skip_training` به‌صورت پیش‌فرض خاموش است. با روشن‌کردن آن، باید `resume_run_id` یک اجرای قبلیِ کامل و دارای Checkpoint را وارد کنید. Workflow Checkpoint را بازیابی می‌کند و فقط ارزیابی را اجرا می‌کند؛ هیچ `partial_fit` یا به‌روزرسانی وزن مدل انجام نمی‌شود. Checkpoint باید کامل باشد و hash و fingerprintهای دیتاست انتخاب‌شده دقیقاً با آن تطبیق داشته باشند؛ در غیر این صورت اجرا به‌جای ارزیابی اشتباه، متوقف می‌شود. در این حالت داده‌های validation/test برای محاسبهٔ معیارها استفاده می‌شوند و گزارش جدید ساخته می‌شود.

## Checkpoint و ادامهٔ آموزش

Workflow مستقل \`workflow_dispatch\` است و با CI اصلی تداخل ندارد. checkpoint:
- پیش از شروع embedding ساخته می‌شود.
- به‌صورت دوره‌ای حین embedding و پس از هر epoch به‌شکل atomic ذخیره می‌شود.
- هنگام دریافت SIGINT/SIGTERM یا رسیدن به بودجه زمانی، وضعیت و embedding cache را ذخیره می‌کند.
- پس از ارزیابی موفق نیز ذخیره می‌شود.
- در هر حالت، مرحله upload با \`always()\` اجرا می‌شود و checkpoint/report تا ۹۰ روز نگه داشته می‌شوند.

بودجه داخلی آموزش ۱۵۰ دقیقه و timeout کل job برابر ۱۸۰ دقیقه است تا زمان کافی برای upload باقی بماند. اگر زمان داخلی تمام شود، گزارش \`paused\` تولید می‌شود و اجرای بعدی با \`resume_run_id\` ادامه می‌دهد. اجرای لغوشده یا timeout شده نیز در صورت وجود artifact قابل resume است. برای resume، seed و دیتاست باید یکسان باشند؛ hash داده و fingerprint پرسش‌ها کنترل می‌شود. اگر checkpoint مربوط به اجرای کامل باشد، اجرای بعدی می‌تواند فقط ارزیابی را تکرار کند یا با افزایش total epochs آموزش را ادامه دهد.

## مدل و معیارها

Embedding با \`intfloat/multilingual-e5-small\` (384 بعد) ثابت است. طبقه‌بند زوج query/passage روی embedding query، passage، اختلاف مطلق، حاصل‌ضرب و cosine آموزش می‌بیند. آستانه فقط با validation تنظیم می‌شود. گزارش، Method B را با E5 cosine baseline مقایسه می‌کند و pair precision/recall/F1/AUC/confusion و query-level MRR، nDCG، Recall و false-accept rate را می‌سنجد.

ارزیابی ranking فقط روی candidateهای judgmentشدهٔ خود benchmark است؛ این عدد را نباید معادل کیفیت retrieval روی کل corpus دانست. PQuAD و MIRACL معیارهای مکمل‌اند، نه جایگزین تست انسانی نهایی در محصول واقعی.

## مسیرهای توسعه بعدی

Hard-negative mining از retrieval، active learning، weak supervision و صف داوری انسانی همچنان ابزارهای اختیاری آینده‌اند؛ هیچ‌کدام در مسیر فعلی برچسب خودکار تولید نمی‌کنند. PerCQA و MSMARCO-fa نیز تا بررسی مجوز/provenance و نیاز واقعی اضافه نمی‌شوند.

هیچ داده، URL، محتوا، index، snapshot یا artifact از Paida قدیمی یا محیط عملیاتی Paida2 وارد این آزمایش نمی‌شود.
