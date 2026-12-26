# پروتکل benchmark و ارزیابی Paida2

## معماری جاری و هدف اندازه‌گیری
انتخاب نهایی Paida2:
- PostgreSQL 19 برای دادهٔ مرجع و عملیات تراکنشی crawler.
- Vespa برای BM25، vector ANN با HNSW و hybrid retrieval/ranking.
- SQLx async برای connection pool و دسترسی Rust.
- `intfloat/multilingual-e5-small` از طریق TEI برای embedding چندزبانه ۳۸۴بعدی.

این پروتکل **انتخاب فناوری را از اثبات عملکرد جدا می‌کند**. انتخاب PostgreSQL/Vespa به معنی اثبات سریع‌تر بودن روی هر workload نیست.

## مجموعه داده
- فقط corpus مصنوعی یا مجموعهٔ مجاز و مستقل که برای Paida2 ساخته شده استفاده شود.
- هیچ URL set، database dump، index، artifact، backup یا رکوردی از Paida قدیمی کپی یا import نشود.
- corpus ثابت باید نسخه، تعداد سند، زبان، طول متن و روش تولید ثبت‌شده داشته باشد.
- دادهٔ آموزش مدل و query set ارزیابی باید جدا باشند.

## لایهٔ PostgreSQL
اندازه‌گیری:
- page upsert/s و link+media transaction/s.
- enqueue/dequeue و queue claim/s در یک worker و چند worker.
- contention و fairness در محدودیت یک URL به ازای هر host در هر batch.
- p50/p95/p99 برای query و transactionها.
- WAL growth، حجم table/index، CPU، RSS، IOPS و recovery پس از process kill.
- مدت و صحت pg_dump/pg_restore و زمان rebuild کامل Vespa.

## لایهٔ Vespa
مقایسه‌ها:
1. BM25-only با rank-profile متنی.
2. dense nearest-neighbor با E5.
3. hybrid BM25 + vector با وزن‌های ثبت‌شده.
4. hybrid با featureهای کیفیت، freshness و spam.
5. HNSW recall و latency در چند مقدار targetHits و تنظیمات گراف.
6. ingest throughput، update/delete throughput و زمان feed-to-visible.

برای هر حالت:
- p50/p95/p99 و QPS در بار ثابت.
- recall@k در مقابل exact nearest-neighbor روی مجموعهٔ کوچک کنترل.
- Hit@10، MRR@10 و nDCG@10 روی queryهای دارای relevance label.
- CPU، RSS، disk، vector memory و تعداد document.
- latency هنگام crawl و index feed هم‌زمان با search.

## کیفیت فارسی
query set باید موارد زیر را پوشش دهد:
- شکل‌های عربی/فارسی حروف، ی/ک، نیم‌فاصله و فاصله.
- پسوندها و پیشوندهای جمع/صرف فعل.
- واژه‌های چندمعنا، اسم خاص، نوشتار محاوره‌ای و غلط تایپی.
- عبارت‌های دقیق و queryهای بلند.
- خبرهای تاریخ‌دار و queryهای تازگی.
- تصویر و ویدئو با متن metadata کوتاه.
برای هر query حداقل چند سند مرتبط و غیرمرتبط با relevance grade ثبت شود. گزارش کلی و برش‌های فارسی/عربی/انگلیسی جدا ارائه شود.

## سرویس embedding
برای multilingual-e5-small:
- prefixهای `query: ` و `passage: ` به‌صورت ثابت و یکسان حفظ شوند.
- warm-up، batch size، concurrency و طول متن کنترل شوند.
- نرخ embedding/s، p95 latency، CPU/RAM و queue wait ثبت شود.
- مدل، revision مدل، TEI image/version و dimension در هر گزارش ثبت شود.
- خطاهای طول ورودی و truncation باید جداگانه اندازه‌گیری شوند.

## مقایسه منصفانه
- سخت‌افزار، RAM limit، disk، OS، kernel و container limits ثابت باشند.
- corpus، query set، concurrency، warm-up و تعداد تکرارها یکسان باشند.
- حداقل ۳ تکرار سرد و ۳ تکرار گرم؛ median و دامنه گزارش شود.
- baseline قدیمی Paida با دادهٔ غیرقابل‌انتقال یا workload متفاوت قابل مقایسه نیست.
- اگر Tantivy/SQLite فقط روی synthetic fixture در دسترس باشند، مقایسه صرفاً microbenchmark و نه نتیجهٔ production است.

## خروجی اجباری گزارش
هر گزارش باید شامل commit SHA، timestamp، hardware, software versions, corpus hash, queries hash, config, p50/p95/p99, throughput, recall/relevance metrics, resource usage و خطاها باشد.
تا زمانی که این گزارش‌ها روی سخت‌افزار مقصد اجرا نشده‌اند، هیچ عددی برای «برتری سرعت» یا «بهبود کیفیت» اعلام نکنید.

## وضعیت تست‌های موجود
smoke testهای فعلی CI فقط preprocessing/analyzer فارسی را بررسی می‌کنند. تست یکپارچهٔ PostgreSQL صف، upsert، رسانه و outbox را پوشش می‌دهد. هنوز benchmark واقعی Vespa، QPS search، کیفیت retrieval و end-to-end live deployment باید اضافه و اجرا شوند.
