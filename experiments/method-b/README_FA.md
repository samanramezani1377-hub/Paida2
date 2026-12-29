# Method B — آموزش مستقل

این آزمایش Direct Answer، src/answer.rs، Vespa و PostgreSQL عملیاتی را تغییر نمی‌دهد.

## قالب canonical
هر خط JSONL یک query و candidateهای همان query است. هر candidate دارای doc_id، text، label و label_source است:
- label=1: مرتبط، بر اساس qrels معتبر یا داوری انسانی.
- label=0: پس از بررسی انسانی نامرتبط.
- label=null: بدون داوری؛ هرگز خودکار منفی فرض نمی‌شود.
- مثبت انسانی باید evidence span داشته باشد.
- تقسیم train/validation/test در سطح query است.
- فقط gold و human وارد آموزش می‌شوند؛ weak suggestion فقط برای اولویت‌بندی داوری است.

## ورود MIRACL
فایل‌های رسمی queries/corpus/qrels را جداگانه دریافت کنید و بیرون از Git نگه دارید:
```bash
python experiments/method-b/data_pipeline.py import-miracl --queries queries.train.tsv --corpus corpus.tsv --qrels qrels.train.tsv --license "CC-BY-SA-4.0" --output data/miracl.jsonl
```
فقط qrels مثبت وارد می‌شوند؛ سندهای بدون judgment ناشناخته می‌مانند.

برای PQuAD از snapshot رسمی JSON استفاده کنید:
```bash
python experiments/method-b/data_pipeline.py import-pquad --input Dataset/Train.json --split train --license "CC-BY-SA-4.0" --corpus-output data/pquad-corpus-train.jsonl --output data/pquad-train.jsonl
python experiments/method-b/data_pipeline.py import-pquad --input Dataset/Validation.json --split validation --license "CC-BY-SA-4.0" --corpus-output data/pquad-corpus-validation.jsonl --output data/pquad-validation.jsonl
python experiments/method-b/data_pipeline.py import-pquad --input Dataset/Test.json --split test --license "CC-BY-SA-4.0" --corpus-output data/pquad-corpus-test.jsonl --output data/pquad-test.jsonl
```
split رسمی هر بخش حفظ می‌شود و corpus هر split جداگانه صادر می‌شود؛ hard-negative mining باید روی corpus همان split انجام شود تا سندهای test به train نشت نکنند. پاسخ مثبت فقط وقتی پذیرفته می‌شود که متن پاسخ در passage موجود باشد؛ سؤال بدون پاسخ فقط وقتی منفی می‌شود که خود dataset آن را صریحاً unanswerable علامت زده باشد. نبودن answer field به‌تنهایی برچسب منفی نمی‌سازد.


## Hard negatives و داوری
```bash
python experiments/method-b/data_pipeline.py mine --dataset data/miracl.jsonl --corpus corpus.jsonl --top-k 8 --output data/mined.jsonl
python experiments/method-b/data_pipeline.py export-queue --dataset data/mined.jsonl --output annotation.csv
python experiments/method-b/data_pipeline.py apply-labels --dataset data/mined.jsonl --labels annotation.csv --output data/adjudicated.jsonl
python experiments/method-b/data_pipeline.py weak-suggestions --dataset data/mined.jsonl --output data/review.jsonl
```
Hard negatives با E5 و پردازش corpus به‌صورت batchهای محدود استخراج می‌شوند؛ حتی corpus چندمیلیونی یک‌جا در RAM embedding نمی‌شود. نتیجه‌ها label=null باقی می‌مانند. Weak suggestions از دو سیگنال مستقل lexical و E5 استفاده می‌کنند؛ تعارض یا اطمینان پایین به ABSTAIN می‌رسد. صف داوری با uncertainty و disagreement اولویت‌بندی می‌شود. هیچ‌کدام به label آموزشی تبدیل نمی‌شوند.

## آموزش و معیارها
```bash
python experiments/method-b/train_eval.py --dataset data/adjudicated.jsonl --embedding-url http://127.0.0.1:8081
```
گزارش pair precision/recall/F1/AUC/confusion و query-level MRR، nDCG، Recall و false-accept روی queryهای بدون positive را می‌سازد. آستانه فقط روی validation انتخاب می‌شود. Resume از replay قطعی نمونه‌های قبلی استفاده می‌کند و تغییر/حذف queryهای قبلی را رد می‌کند.

## مجموعه‌های داده و اندازه هدف
MIRACL برای relevance و hard negatives؛ PQuAD برای answerability/evidence فارسی؛ PerCQA برای answer selection؛ MSMARCO-fa صرفاً منبع کمکی ترجمه‌شده؛ SWIM-IR الگوی تولید synthetic query است. نسخه و مجوز هر snapshot باید بررسی شود. PerCQA نیازمند بررسی provenance و شرایط استفاده تجاری است.
هدف مهندسی پس از گردآوری/داوری: ۲۰k–۵۰k پرسش مستقل و ۱۰۰k–۳۰۰k pair؛ این اعداد تضمین کیفیت نیستند. حداقل ۱k query test انسانیِ قفل‌شده پیشنهاد می‌شود. ابزارها خودشان gold labels تولید نمی‌کنند.

هیچ داده، URL، محتوا، index، snapshot یا artifact از Paida قدیمی یا محیط عملیاتی Paida2 وارد این آزمایش نمی‌شود. فایل‌های حجیم در Git commit نشوند.
