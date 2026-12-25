<div dir="rtl">

# کلونر و ترکینگ ۲۴/۷ کانال تلگرام (کاملاً تحت وب، بدون نیاز به `.env`)

**[English README](./README.md)** | **نسخه فارسی**

این پروژه بدون نیاز به فایل `.env` یا تنظیمات دستی ترمینالی، مدیریت کامل کلون و ترکینگ کانال‌های تلگرام را داخل **پنل وب فارسی (RTL)** با لاگین امن نام کاربری و رمز عبور در اختیار شما قرار می‌دهد.

![نمای کلی داشبورد](./docs/screenshots/02-dashboard.png)

## امکانات کلیدی

- **بدون نیاز به `.env`**:
  - هیچ فایل `.env` لازم نیست؛ برنامه را اجرا کنید و در مرورگر باز کنید.
  - تمام تنظیمات، اکانت مدیر، API تلگرام (رمزنگاری‌شده با Fernet)، کانال‌های ساخته‌شده و تاریخچه در پوشه `data/` ذخیره می‌شوند.
- **لاگین امن پنل مدیریت**:
  - ساخت حساب مدیر در اولین اجرا از طریق مرورگر (نام کاربری + رمز عبور)
  - هش رمز با `scrypt`، کوکی `HttpOnly` + `SameSite=Lax`، محافظت کامل CSRF، محدودیت ضد Brute-Force و مدیریت نشست‌های فعال
- **ورود کامل اکانت تلگرام داخل سایت (با پشتیبانی 2FA)**:
  - وارد کردن `API ID`، `API Hash` و شماره تلفن مستقیم داخل سایت
  - ارسال و تایید کد ۵ رقمی تلگرام
  - **پشتیبانی کامل از رمز دومرحله‌ای (2FA / Cloud Password)** با نمایش خودکار راهنمای رمز (`Hint`) اکانت شما و پیام‌های خطای واضح فارسی
- **ساخت کانال مقصد با اسم دلخواه و مدیریت داخل سایت**:
  - ساخت کانال خصوصی جدید در تلگرام با نام و توضیحات دلخواه (چه به‌صورت مستقل و چه یک‌جا هنگام ساخت کلون)
  - تولید و کپی خودکار لینک دعوت، تغییر نام کانال، ویرایش توضیحات، کپی آیدی و حذف کانال مستقیم از پنل
  - بررسی کانال سورس (مبدا) قبل از کلون و نمایش لیست کانال‌های عضو‌شده در اکانت برای انتخاب یک‌کلیکی
- **بهینه ویژه ویدیو و عکس + ترکینگ همیشگی ۲۴/۷**:
  - کپی سمت-سرور تلگرام (بدون دانلود و آپلود مجدد؛ انتقال فوری حتی برای ویدیوهای حجیم) همراه با پشتیبانی از `supports_streaming`
  - رفع خودکار خطای `FileReferenceExpiredError` برای ویدیوهای آرشیوی و صف‌های طولانی
  - ارسال یکپارچه آلبوم‌های عکس و ویدیو در همگام‌سازی تاریخچه و حالت زنده (`events.Album`)
  - فیلتر اختصاصی محتوا: **ویدیو و عکس (پیش‌فرض)**، **استخراج خودکار فایل‌های ZIP و آپلود مدیا به‌صورت ویدیو/عکس بومی (نه سند)**، فقط ویدیو، فقط عکس، همه پیام‌ها، همه رسانه‌ها، فقط متن
  - **استخراج امن آرشیو ZIP**: محافظت در برابر Zip Slip و Zip Bomb، تبدیل/نرمال‌سازی خودکار عکس‌ها (`WEBP`/`PNG`/ابعاد بزرگ) به JPEG استاندارد تلگرام و ارسال ویدیوها با `force_document=False`، `supports_streaming=True`، ابعاد/مدت‌زمان و تامبنیل (در صورت نصب `ffmpeg` در سیستم یا داکر).
  - **ترکینگ همیشگی ۲۴/۷ ترکیبی**: دریافت لحظه‌ای (`events.NewMessage` / `events.Album`) + **ناظر خودکار پشتیبان (Watchdog)** که اتصال را زنده نگه می‌دارد، در صورت قطعی اینترنت دوباره وصل می‌شود و هر ویدیو یا عکس جدیدی را که در زمان قطعی منتشر شده باشد بلافاصله کلون می‌کند.

## تصاویر محیط پنل

<table>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/01-login.png" alt="صفحه ورود" />
      <br /><sub><b>صفحه ورود امن پنل</b></sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/03-telegram-auth.png" alt="ورود تلگرام و 2FA" />
      <br /><sub><b>اتصال اکانت تلگرام و تایید دومرحله‌ای 2FA</b></sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/04-channels-manager.png" alt="ساخت و مدیریت کانال" />
      <br /><sub><b>ساخت کانال جدید و بررسی سورس</b></sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/05-clones-tracking.png" alt="کلون‌ها و ترکینگ" />
      <br /><sub><b>مدیریت کلون‌ها و ترکینگ ۲۴/۷</b></sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="./docs/screenshots/06-history.png" alt="تاریخچه پیام‌ها" />
      <br /><sub><b>تاریخچه ویدیو، عکس و فایل‌های ZIP</b></sub>
    </td>
    <td align="center" width="50%">
      <img src="./docs/screenshots/07-settings-light.png" alt="تنظیمات و پوسته روشن" />
      <br /><sub><b>تنظیمات، نشست‌های امنیتی و پوسته روشن</b></sub>
    </td>
  </tr>
</table>

---

## راه‌اندازی سریع با Docker (پیشنهادی)

ایمیج آماده چندمعماری (`amd64` و `arm64` همراه با `ffmpeg`) روی GitHub Container Registry منتشر شده است:

```bash
docker run -d \
  --name telegram-channel-mirror \
  --restart unless-stopped \
  -p 8080:8080 \
  -v $(pwd)/data:/app/data \
  ghcr.io/amirwopi/telegram-channel-mirror:latest
```

یا با **Docker Compose**:

```bash
git clone https://github.com/Amirwopi/telegram-channel-mirror.git
cd telegram-channel-mirror
docker compose up -d
# یا برای بیلد مستقیم از سورس:
# docker compose up -d --build
```

پنل وب روی `http://localhost:8080` آماده است.

---

## راه‌اندازی سریع با Python

```bash
python -m venv .venv
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# Linux / macOS:
source .venv/bin/activate

pip install -r requirements.txt
python main.py
```

مرورگر را باز کرده و به آدرس `http://localhost:8080` بروید:

۱. در اولین ورود، **نام کاربری و رمز عبور مدیر پنل** را بسازید.  
۲. از منوی **اکانت تلگرام (لاگین / 2FA)** وارد حساب تلگرام خود شوید (`API ID` و `API Hash` از `my.telegram.org`).  
۳. از منوی **کلون‌ها و ترکینگ** یا **ساخت و مدیریت کانال**، کانال سورس را انتخاب کنید، اسم کانال جدید مقصد را بنویسید و روی **ذخیره و شروع ترکینگ** بزنید.

---

## بازیابی رمز عبور مدیر پنل (در صورت فراموشی)

```bash
python main.py --reset-admin --username admin
```

در Docker:

```bash
docker compose exec -it mirror python main.py --reset-admin --username admin
```

---

## نکات مهم

- تمام فایل‌های حساس (`mirror.sqlite3`، `telegram_user.session` و `.secret_key`) داخل پوشه `data/` ذخیره می‌شوند؛ هرگز این پوشه را در Git آپلود یا با دیگران به اشتراک نگذارید.
- برای انتشار روی سرور اینترنتی، پنل را پشت Reverse Proxy با **HTTPS** (مانند Nginx یا Caddy) قرار دهید و متغیرهای محیطی `WEB_COOKIE_SECURE=true` و `WEB_TRUST_PROXY=true` را فعال کنید.

</div>
