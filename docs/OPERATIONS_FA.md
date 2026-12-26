# عملیات سرور

قبل از هر کاری از `paida-data`، `paida-images-v*` و داده سرور فعلی یک کپی بیرون از GitHub و سرور بگیر.

## نصب

```
git clone -b claude https://github.com/samanramezani1377-hub/Paida2.git
cd Paida2 && sudo deploy/install.sh
```

مسیرهای Paida2 (`/var/lib/paida2` و سرویس `paida2`) از نصب قدیمی جداست، پس نصب قبلی دست نمی‌خورد.

## مهاجرت داده

سرویس‌های قدیمی را متوقف کن. کاربر `paida` باید فایل‌های منبع را بخواند.

```
sudo -u paida paida2 --data /var/lib/paida2/data migrate \
  --from /var/lib/paida/data-live \
  --images-db /var/lib/paida/images/images.db \
  --admin-db /var/lib/paida/admin/admin.db
sudo systemctl enable --now paida2
```

مسیر `--from` پوشه‌ای است که `paida.db` فعلی در آن است. اگر داده قبلی ندارید، به‌جای مهاجرت `admin-init` را اجرا کنید. برگشت: سرویس `paida2` را متوقف و سرویس قدیمی را روشن کنید.

برای مهاجرت، دیسک باید دست‌کم سه برابر حجم داده جا داشته باشد.

## بک‌آپ و بازیابی

بک‌آپ روزانه خودکار است و در `/var/lib/paida2/backup` می‌ماند. بک‌آپ روی همان دیسک با خرابی دیسک از بین می‌رود، پس یک کپی بیرونی هم نگه دار.

```
sudo systemctl stop paida2
sudo -u paida env PAIDA_BACKUP_DIR=/var/lib/paida2/backup paida2 --data /var/lib/paida2/data restore
sudo systemctl start paida2
```

## به‌روزرسانی

`git pull` و سپس `sudo deploy/update.sh`. برگشت: `sudo deploy/update.sh rollback`.
