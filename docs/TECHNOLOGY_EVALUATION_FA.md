# تصمیم نهایی فناوری Paida2

## اصل تصمیم
معماری مصوب از این commit به بعد **Vespa + PostgreSQL + multilingual E5** است. عوض‌کردن فناوری به‌تنهایی تضمین نمی‌کند همه queryها سریع‌تر یا نتایج بهتر شوند؛ معیار نهایی benchmark یک workload ثابت روی سخت‌افزار هدف است.

## معماری نهایی
| لایه | انتخاب | مسئولیت |
|---|---|---|
| Search / retrieval | **Vespa** | BM25، فیلترها، vector ANN با HNSW، جست‌وجوی hybrid و ranking |
| Operational database | **PostgreSQL 19** | صفحات مرجع، hostها، crawl queue، robots، link graph، metadata و outbox |
| Rust data access | **SQLx 0.9 async** | connection pool، queryهای async و transactionهای PostgreSQL |
| Embeddings | **intfloat/multilingual-e5-small** | embedding چندزبانه ۳۸۴بعدی برای query و passage |
| Inference serving | **Hugging Face TEI** | سرویس جداگانه batch embedding |
| Application | Rust + Tokio + Axum | API، crawler، scheduler و هماهنگ‌سازی ingestion |

## چرا Vespa
Vespa در یک موتور، retrieval متنی BM25، vector nearest-neighbor و hybrid ranking را فراهم می‌کند. بنابراین Tantivy و یک vector database جدا در این معماری لازم نیستند. سندهای قابل جست‌وجو در Vespa یک projection مشتق‌شده هستند؛ PostgreSQL مرجع قطعی داده و وضعیت باقی می‌ماند.

## چرا PostgreSQL به‌جای SQLite
Paida2 فقط فایل ایندکس نیست. صف URL، lease چند worker، محدودیت میزبان، robots cache، page upsert، media tombstone و link graph به transaction و query رابطه‌ای احتیاج دارند. PostgreSQL با MVCC و چند session مستقل، مسیر طبیعی‌تری برای workerهای هم‌زمان و رشد لایه برنامه است. SQLx نیز connection pool و API async Rust را فراهم می‌کند.

این یک **تصمیم مهندسی بر اساس workload مورد انتظار** است، نه ادعای عددی مبنی بر سریع‌تر بودن PostgreSQL در تمام workloadها. SQLite ممکن است برای workload تک‌نویسنده کوچک کم‌هزینه‌تر باشد؛ انتخاب آن برای معماری چند worker مناسب‌تر تشخیص داده نشد. benchmark نهایی باید p95، throughput، RAM، disk I/O و recovery را ثبت کند.

## مرز مسئولیت DB و search engine
- PostgreSQL تنها منبع truth برای صفحات و crawl state است.
- Vespa اسناد جست‌وجوپذیر را نگه می‌دارد و از PostgreSQL قابل بازسازی است.
- indexed_at فقط بعد از feed موفق در Vespa ثبت می‌شود.
- feedها شناسه پایدار و idempotent دارند؛ توقف بین feed و acknowledgement باعث از دست رفتن سند نمی‌شود و replay امن است.
- عملیات چندرکوردی در PostgreSQL انجام می‌شود؛ Vespa به‌عنوان DB تراکنشی crawler استفاده نمی‌شود.

## بازیابی و embedding
Vespa از schema application package و vector tensor ۳۸۴بعدی استفاده می‌کند. query و passage برای E5 با prefix مربوط فرستاده می‌شوند. اگر cluster جست‌وجو خالی شود، outbox در PostgreSQL برای بازایندکس فعال می‌شود. وزن‌های ranking فعلی baseline مهندسی‌اند و تا ارزیابی با queryهای برچسب‌خورده نباید مدل نهایی تلقی شوند.

## نیاز منابع و ریسک عملیات
این معماری از SQLite/Tantivy سنگین‌تر است: PostgreSQL، Vespa و سرویس مدل embedding جداگانه اجرا می‌شوند. برای استقرار اولیه، VPS با حداقل حدود ۸ GiB RAM و ترجیحاً ۱۲ GiB یا بیشتر نقطه شروع معقول‌تری است؛ نیاز نهایی باید با تعداد سند و نرخ ingest اندازه‌گیری شود. همه سرویس‌ها در Compose فقط روی loopback publish می‌شوند و نباید مستقیم روی اینترنت باز شوند.

## مواردی که هنوز باید اثبات شوند
1. تست end-to-end با Vespa واقعی: deploy schema، feed، delete، BM25، vector و hybrid query.
2. تست PostgreSQL چند worker: SKIP LOCKED، fairness، lease expiry و retry.
3. benchmark ثابت: Vespa BM25 در برابر hybrid، مدل embedding CPU و تنظیمات batch/concurrency.
4. کیفیت فارسی: MRR/nDCG@10/hit@10 روی query set برچسب‌خورده و مستقل.
5. p50/p95/p99 و throughput در زمان crawl هم‌زمان با search.
6. backup/restore PostgreSQL و rebuild کامل Vespa از outbox.
7. تست پایداری ۷۲ ساعته روی VPS مقصد.

هیچ کدام از این کارها به انتقال داده یا Artifact از Paida قدیمی وابسته نیستند.

## زمان‌بند تطبیقی و اجرای پیوسته

سرویس `serve` حلقه‌های پس‌زمینه را همراه API روشن می‌کند؛ برای Crawl، تحلیل محتوا، صف ایندکس و Embedding نیازی به اجرای دستی workflow جداگانه نیست. خزنده و ایندکسر به‌صورت پیوسته outbox و صف PostgreSQL را تخلیه می‌کنند.

- خزنده از worker pool پویا استفاده می‌کند و هر worker یک lease مستقل می‌گیرد.
- فاصلهٔ درخواست هر میزبان با یک gate مشترک بین workerها کنترل می‌شود تا افزایش هم‌زمانی، محدودیت `robots.txt` را دور نزند.
- `ResourceGovernor` بر اساس تعداد CPU، Load Average، حافظهٔ آزاد و تعداد جست‌وجوهای فعال، هم‌زمانی Crawl و اندازهٔ batch ایندکس را تنظیم می‌کند.
- فشار جست‌وجو، ظرفیت پس‌زمینه را کاهش می‌دهد؛ با آزادشدن منابع، ظرفیت به‌تدریج از نو محاسبه و افزایش می‌یابد.
- صف‌ها و leaseها در PostgreSQL مرجع پایدار هستند؛ workerها در حافظه فقط ظرفیت اجرا را مدیریت می‌کنند.
- سقف‌های حفاظتی فعلی ۶۴ worker خزش و batch ایندکس ۵۱۲ سند است؛ این سقف‌ها guardrail هستند، نه مقدار ثابت اجرا.

این کنترل‌گر فعلاً از Load Average و MemAvailable لینوکس استفاده می‌کند. در محیط‌هایی که این سنجه‌ها در دسترس نیستند، بودجهٔ محافظه‌کارانه‌تر انتخاب می‌شود. عدد worker به معنی نرخ مجاز درخواست برای یک دامنه نیست؛ محدودیت هر دامنه همچنان مستقل و تابع robots است.

## محدودیت‌های باقی‌مانده برای اثبات ظرفیت

Adaptive scheduling زیرساخت تخصیص منابع را فراهم می‌کند، اما ظرفیت نهایی باید با benchmark بار واقعی تأیید شود. هنوز باید تست فشار چندساعته با جست‌وجوی هم‌زمان و Crawl، بررسی مصرف CPU/RAM سرویس TEI و Vespa، و تست fairness چند میزبان اجرا شود. تا قبل از این آزمون‌ها نباید ادعای بهره‌برداری کامل از ۱۰۰٪ منابع یا عدد throughput قطعی مطرح شود.
