# SURENA offline installation · نصب آفلاین سورنا

[فارسی](#فارسی) · [English](#english) · [Online installation](installation.md) · [All releases](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases)

## فارسی

بستهٔ آفلاین برای نصب تازه در سرور ایران یا هر سروری است که به GitHub و مخزن Ubuntu دسترسی ندارد. هر فایل `.run` مخزن محلی APT، وابستگی‌های Python، فایل‌های اجرایی و هر دو نصاب مستر و نود را همراه دارد. نسخهٔ Ubuntu باید دقیقاً با نام فایل تطبیق داشته باشد. به AMD64، `sudo`، `systemd`، دستگاه `TUN` و فضای آزاد برای استخراج و نصب نیاز دارید.

### انتخاب و انتقال فایل

از یک دستگاه دارای اینترنت، [نسخه‌های GitHub](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases) را باز کنید. در همان انتشار `readiness-*`، مقدار کامل **Source commit** و این دو فایل را بردارید.

| نسخهٔ سرور | نصاب AMD64 | فایل کنترل SHA256 |
| --- | --- | --- |
| Ubuntu 22.04 LTS | `SURENA-offline-ubuntu2204-amd64.run` | `SURENA-offline-ubuntu2204-amd64.run.sha256` |
| Ubuntu 24.04 LTS | `SURENA-offline-ubuntu2404-amd64.run` | `SURENA-offline-ubuntu2404-amd64.run.sha256` |
| Ubuntu 26.04 LTS | `SURENA-offline-ubuntu2604-amd64.run` | `SURENA-offline-ubuntu2604-amd64.run.sha256` |

هر دو فایل را با `scp` یا SFTP به سرور مقصد منتقل کنید. مثال برای Ubuntu 24.04 با یک نشانی نمونه:

```bash
scp SURENA-offline-ubuntu2404-amd64.run{,.sha256} admin@192.0.2.10:~/
```

در ترمینال سرور مقصد به پوشهٔ فایل‌ها بروید. `installer` را با نام متناسب با Ubuntu و `rev` را با کامیت کامل انتشار جایگزین کنید. فقط اگر بررسی SHA256 موفق بود، نصب را اجرا کنید.

```bash
. /etc/os-release
printf '%s %s\n' "$VERSION_ID" "$(dpkg --print-architecture)"
installer=SURENA-offline-ubuntu2404-amd64.run
rev=COMMIT_SHA
sha256sum -c "$installer.sha256"
```

**روی مستر تازه**

```bash
sha256sum -c "$installer.sha256" && sudo bash "$installer" --readiness "$rev"
```

**روی هر نود تازه**

```bash
sha256sum -c "$installer.sha256" && sudo bash "$installer" --node --readiness "$rev"
```

### بررسی و دسترسی

- مستر با `sudo surena-panel` مدیریت می‌شود. فایل `/opt/surena-releases/CURRENT` را با شناسهٔ انتشار تطبیق دهید. اطلاعات اولیهٔ ورود در `/root/irangate-offline-initial-credentials.txt` نگهداری می‌شود.
- در حالت پیش‌فرض پنل آفلاین روی loopback در دسترس است. از دستگاه مدیریت با `ssh -N -L 8614:127.0.0.1:8614 admin@192.0.2.10` وصل شوید و `http://127.0.0.1:8614/` را باز کنید. پورت را مطابق خروجی نصاب انتخاب کنید. برای HTTPS عمومی، گواهی معتبر را پیش از نصب آماده کنید یا از یک پراکسی HTTPS امن استفاده کنید.
- نود با `sudo surena-node` مدیریت می‌شود. نسخه در `/opt/irangate-node-agent/INSTALL_REVISION` ثبت می‌شود. برای ثبت Agent در مستر و محدودکردن دسترسی مدیریتی از [راهنمای نود](../node/README.md) استفاده کنید.
- برای ادامهٔ نصب ناقص **مستر**، همان فایل و همان SHA را با `--resume --readiness "$rev"` اجرا کنید. برای سرور نصب‌شده از [مسیر رسمی ارتقا و بازیابی](EXISTING-SERVER-OPERATIONS.md) استفاده کنید. بررسی نسخه‌های جدید با گزینهٔ ۱۳ به دسترسی شبکهٔ مستر به GitHub نیاز دارد.

## English

The AMD64 self-extracting bundle contains local APT packages, Python dependencies, compiled tools and installers for both Master and Node. Use a fresh Ubuntu 22.04, 24.04 or 26.04 host matching the download. The destination needs `sudo`, `systemd`, `/dev/net/tun` and room to extract the bundle.

1. From an internet-connected device, open a `readiness-*` [pre-release](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases). Copy its full source commit and download the installer and matching `.sha256` listed in the [file table](#انتخاب-و-انتقال-فایل).
2. Transfer both files to the destination and run `sha256sum -c "$installer.sha256"` using the downloaded installer filename. Proceed after the checksum passes.
3. On the Master, run `sudo bash "$installer" --readiness "$rev"`. On each Node, run `sudo bash "$installer" --node --readiness "$rev"`. Set `rev` to the release's full source commit.
4. Check the installed revision in `/opt/surena-releases/CURRENT` on the Master or `/opt/irangate-node-agent/INSTALL_REVISION` on a Node. Use the local SSH tunnel or your configured HTTPS endpoint for the Master. Register each Node in the Master over a private or encrypted link.

Candidate releases have workflow checks for dependency closure, source revision and archive integrity. See the [release gates](PRODUCTION-READINESS-PR36.md) for runtime acceptance. For the stable channel, download [Latest](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases/latest) and follow that release's installer instructions. [Existing server upgrades](EXISTING-SERVER-OPERATIONS.md) · [Node administration](../node/README.md)
