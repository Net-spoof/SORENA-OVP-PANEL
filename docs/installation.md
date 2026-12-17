# SURENA — Installation / نصب سورنا

<p align="center"><img src="../webpanel/frontend/logo/surena.webp" width="104" alt="SURENA"></p>

<div dir="rtl" align="right">

## فارسی — نصب آنلاین

روش مستقیم برای نصب **پنل مرکزی (Master)** روی VPS تازه Ubuntu 22.04/24.04 amd64:

<div dir="ltr" align="left">

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates
git clone --branch l2tp-dev --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git
cd SORENA-OVP-PANEL
sudo bash install.sh
```

</div>

نصاب IP/دامنه، پورت OpenVPN، پورت پنل (8080 پیش‌فرض)، پورت سابسکریپشن (8090 پیش‌فرض) و اطلاعات ادمین را می‌پرسد. **رمز قوی و غیرپیش‌فرض انتخاب کنید.** این روش برای نصب تازه است، نه ارتقای مستر فعال.

نصب **Node** روی سرور جداگانه:

<div dir="ltr" align="left">

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates
git clone --branch l2tp-dev --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git
cd SORENA-OVP-PANEL
sudo bash node/install-node.sh
```

</div>

پس از نصب نود، `sudo Serena-node` را برای مدیریت اجرا کنید. Agent URL و توکن ایجادشده را در **Master → Nodes → Add Node** وارد کنید. فقط IP مستر باید به Agent و Control دسترسی داشته باشد.

<a id="readiness-fresh-install"></a>

### نصب تازهٔ نسخهٔ کاندید PR #36

برای نصب یک نسخهٔ یکسان روی Master و Node، شناسهٔ کامل همان کامیت را مشخص کنید. این فرمان‌ها روی دو سرور تازه و جداگانه اجرا می‌شوند. روی هر دو سرور ابتدا Git و گواهی‌های CA را نصب کنید.

<div dir="ltr" align="left">

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates
git clone --branch fix/production-readiness-20261216 --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git
cd SORENA-OVP-PANEL
rev=COMMIT_SHA
git checkout --detach "$rev"
```

روی Master اجرا کن.

```bash
sudo bash install.sh --readiness "$rev"
```

روی Node اجرا کن.

```bash
sudo bash node/install-node.sh --readiness "$rev"
```

</div>

بعد از موفقیت Master، گزینهٔ ۱۳ همان شاخهٔ اصلاحات را دنبال می‌کند. نسخهٔ نصب‌شدهٔ Master در `/opt/surena-releases/CURRENT` و نسخهٔ نصب کامل Node در `/opt/irangate-node-agent/INSTALL_REVISION` ثبت می‌شود. نصب‌کننده ابتدا تطابق سورس و وضعیت تازه بودن سرور را می‌سنجد و نسخه را بعد از بررسی سرویس‌ها ثبت می‌کند. این کاندید برای نصب آزمایشی است و وضعیت انتشار در [گزارش PR #36](PRODUCTION-READINESS-PR36.md) ثبت شده است.

- [راهنمای کامل نصب و اتصال نود](../node/README.md)
- [نصب آفلاین مستر (جایگزین اختیاری)](OFFLINE-RELEASE.md)
- [ارتقا و مدیریت امن سرورهای موجود](EXISTING-SERVER-OPERATIONS.md)

</div>

## English — Online Installation

Install the **Master** on a fresh Ubuntu 22.04/24.04 amd64 VPS:

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates
git clone --branch l2tp-dev --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git
cd SORENA-OVP-PANEL
sudo bash install.sh
```

The installer asks for the IP/domain, OpenVPN settings, panel port (8080 default), subscription port (8090 default), and admin credentials. **Choose a strong, non-default password.** This is a fresh install, not a production upgrade.

Install a **Node** on a separate server:

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates
git clone --branch l2tp-dev --single-branch https://github.com/Net-spoof/SORENA-OVP-PANEL.git
cd SORENA-OVP-PANEL
sudo bash node/install-node.sh
```

Manage it with `sudo Serena-node`. Register the output Agent URL and secret token under **Master → Nodes → Add Node**. Restrict administrative Node ports to the Master IP.

For PR #36 candidate installs, use the same clean, pinned checkout of `fix/production-readiness-20261216` on both fresh servers. Pass `--readiness COMMIT_SHA` to `install.sh` on the Master and to `node/install-node.sh` on the Node. After the Master's health checks pass, option 13 follows the readiness channel. See the [candidate install commands](#readiness-fresh-install).

- [Detailed Node setup and pairing](../node/README.md)
- [Optional offline Master installer](OFFLINE-RELEASE.md)
- [Safe operations on existing servers](EXISTING-SERVER-OPERATIONS.md)

**Support / پشتیبانی:** [@NET_SPOOF](https://t.me/NET_SPOOF)
